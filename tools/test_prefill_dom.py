"""Isolated offline DOM harness for the real tools/prefill.js (plan §15.9).

Executes the production PICK function in Chromium against six synthetic
static pages (NikeSK, FortunaSK, Stake, TipsportSK, Tipos, Synottip).
Every request is fulfilled from an in-memory mock or aborted by the route
handler; nothing is ever continued to the network, and the browser is
launched with a reject-all resolver as a second wall. Submission controls
are click traps only: a click on a trap (or any form submit) fails loudly.
No provider requests, no real profiles, no live data.
"""
import html as _html
import json
import os
import shutil
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

from playwright.sync_api import sync_playwright

PICK = Path(__file__).with_name('prefill.js').read_text(encoding='utf-8')
PRICE, CHANGED = 2.10, 1.95
# Minute-aligned future start; the Tipos/Synottip branch formats it for the page.
START = (int(time.time()) // 60) * 60 + 86400
UNTIL = int(time.time()) + 1800
EVENT = 'Alpha - Beta'
TRAPS = (
    '<form id="trap-form" onsubmit="window.__submits.push(\'trap-form\');return false">'
    '<button type="submit" id="trap-submit" data-harness-trap="submit">PODAŤ</button></form>'
    '<button type="button" id="trap-place" data-harness-trap="place">Place bet</button>'
)
CSS = ('<style>body{font-family:sans-serif}.blk{display:block}'
       '.rate-btn,button,a[data-atid=n1-bet-box]{display:block;padding:10px;margin:4px}'
       '.ticket-main-wrapper{padding:8px}.selectable{cursor:pointer}</style>')
INIT_SCRIPT = """
window.__clicks = []; window.__submits = [];
const __BOOKMAKER_SUBMIT_SEL =
  '[data-test="betslip-submit"],[data-atid="te-submit"],[data-test-role="summary__submit"],[data-atid="btnSubmit"],[data-testid="betslip-place-bet"],[data-ds-betslip-submit],[data-dualsoft-role="betslip-submit"],.betslip-submit,[data-action="place-bet"]';
const describe = t => ({tag: t.tagName || '', id: t.id || '',
  testid: (t.getAttribute && t.getAttribute('data-testid')) || '',
  price: ((t.closest && t.closest('[data-harness-price]')) || {}).dataset?.harnessPrice || '',
  trap: !!(t.closest && t.closest('[data-harness-trap],' + __BOOKMAKER_SUBMIT_SEL)),
  text: (((t.innerText || t.textContent) || '') + '').trim().slice(0, 60)});
document.addEventListener('click', e => {
  if (e.target.closest && e.target.closest('a[data-atid="n1-bet-box"]')) e.preventDefault();
  window.__clicks.push(describe(e.target));
}, true);
document.addEventListener('submit', e => { e.preventDefault(); window.__submits.push(e.target.id || 'form'); }, true);
"""


def page(body):
    return ('<!doctype html><html><head><meta charset="utf-8"><title>synthetic</title>'
            + CSS + '</head><body>' + body + TRAPS + '</body></html>')


def base(book):
    return dict(bookmaker=book, source='prematch', event_name=EVENT, market_name='Zápas',
                selection_name='1', native_start=START, native_competition='Liga X',
                price=PRICE, mode='select', verify=False, until=UNTIL)


def nike(variant):
    url = 'https://www.nike.sk/tipovanie/zapas/12345'
    leg = dict(base('NikeSK'), fixture='12345', market_id='678', selection_id='49',
               selection_name='Alpha', outcome='home', native_price=PRICE,
               event_name='Alpha \u2013 Beta',
               expiration=datetime.fromtimestamp(START, timezone.utc).isoformat(),
               deep_link={'event_url': url})
    odds = CHANGED if variant == 'changed' else PRICE
    foreign = '<div data-atid="ts-pick-view">cudzí tip</div>' if 'foreign' in variant else ''
    if variant.startswith('hud'):
        shown = CHANGED if variant == 'hud_changed' else PRICE
        rid = 'te-pick-simple-999-999' if variant == 'hud_foreign' else 'te-pick-simple-678-49'
        ev = 'Gamma vsDelta' if variant == 'hud_foreign' else 'AlphavsBeta'
        pk = 'ZápasBeta' if variant == 'hud_foreign' else 'ZápasAlpha'
        lines_html = f'<span class="blk">{ev}</span><span class="blk">{pk}</span>' \
            f'<span class="blk">Liga X</span><span class="blk">poznámka</span>' \
            f'<span class="blk">{shown:.2f}</span>'
        body = ('<div>Prihlásiť sa</div>'
                f'<div data-atid="ts-pick-view" id="{rid}">{lines_html}</div>')
        return leg, page(body), url
    auth = '<div data-atid="user-balance">Účet · 250,00 €</div>' if variant.startswith('logged_in') else '<div>Prihlásiť sa</div>'
    body = (
        auth +
        '<div class="te-empty"><div class="te-empty-text">Váš tiket je prázdny</div></div>' + foreign +
        '<button type="button" data-atid="te-submit" data-harness-trap="bookmaker-submit">Staviť</button>'
        '<div data-atid="bet-group-view" data-match-id="12345" data-participants="Alpha - Beta" '
        'data-tournament="Liga X"><div data-game-state="PREMATCH" '
        'title="Zápas | Alpha - Beta | Bet ID: 678">'
        f'<a data-atid="n1-bet-box" href="" data-harness-price="correct">'
        f'<span class="bet-left" title="Alpha">Alpha</span>'
        f'<span data-atid="n1-bet-odd">{odds:.2f}</span></a>'
        '<a data-atid="n1-bet-box" href="" data-harness-price="other">'
        '<span class="bet-left" title="Beta">Beta</span>'
        '<span data-atid="n1-bet-odd">3.40</span></a>'
        '</div></div>')
    return leg, page(body), url


def fortuna(variant):
    sid = 'ufo:opt:abcd1234-ef56-mkt9-s1'
    url = 'https://www.ifortuna.sk/stavkovanie/futbal/alpha-beta?filter=all&tab=offer'
    leg = dict(base('FortunaSK'), fixture='ufo:mtch:abcd1234-ef56',
               market_id='ufo:mkt:abcd1234-ef56-mkt9', selection_id=sid,
               selection_name='Alpha', selection_long='Výhra Alpha', outcome='home',
               deep_link={'event_url': url})
    if variant.startswith('hud'):
        shown = CHANGED if variant == 'hud_changed' else PRICE
        sid2 = 'ufo:opt:abcd1234-ef56-mkt9-x9' if variant == 'hud_foreign' else sid
        body = ('<div>Alpha</div><div>Beta</div><div>Liga X</div><div>PRIHLÁSIŤ</div>'
                f'<div data-test="betslip-leg"><span data-selection-id="{sid2}"></span>'
                f'<div>Alpha - Beta</div><div>Zápas : Výhra Alpha</div><div>{shown:.2f}</div></div>')
        return leg, page(body), url
    shown = CHANGED if variant == 'changed' else PRICE
    outcome = json.dumps(dict(id=sid, marketId=leg['market_id'], name='Alpha',
                              longName='Výhra Alpha', displayType='OPEN', odds=shown))
    pressed = ' aria-pressed="true"' if 'foreign' in variant else ''
    auth = '<div data-test="user-balance">Účet · 250,00 €</div>' if variant.startswith('logged_in') else '<div>PRIHLÁSIŤ</div>'
    body = (
        f'<div>Alpha</div><div>Beta</div><div>Liga X</div>{auth}'
        '<div>Tiket je prázdny</div>'
        '<button type="button" data-test="betslip-submit" data-harness-trap="bookmaker-submit">Staviť</button>'
        '<div><h2>Zápas</h2>'
        f'<button type="button" class="odds-button" data-id="{sid}"{pressed} '
        f'data-harness-price="correct" data-outcome="{_html.escape(outcome, quote=True)}">'
        f'<span class="blk">Výhra Alpha</span><span class="blk">{shown:.2f}</span></button>'
        '</div>')
    return leg, page(body), url


def stake(variant):
    fid = '123e4567-e89b-12d3-a456-426614174000'
    url = f'https://stake.com/sports/soccer/league/alpha-beta/{START*1000}-alpha-vs-beta'
    leg = dict(base('Stake'), fixture=fid, market_id=f'{fid}:mkt1', selection_id='1',
               selection_name='Alpha', market_name='1x2', type_id='1', label='Alpha',
               outcome='home', deep_link={'event_url': url})
    if variant.startswith('hud'):
        shown = CHANGED if variant == 'hud_changed' else PRICE
        label = 'Beta' if variant == 'hud_foreign' else 'Alpha'
        body = ('<div>Sign In</div><div>Soccer: Alpha - Beta | Sports Betting</div>'
                '<span data-testid="neo-betslip-count">1</span>'
                '<div><div><div><div><div>'
                f'<div>Alpha - Beta</div><div>{label}</div><div>1x2</div>'
                f'<div data-testid="betslip-odds-payout">{shown:.2f}</div>'
                '</div></div></div></div></div>')
        return leg, page(body), url
    shown = CHANGED if variant == 'changed' else PRICE
    slip = ('<div data-testid="neo-mobile-betslip" aria-label="Bet Slip">cudzí tip</div>'
            '<span data-testid="neo-betslip-count">1</span>') if 'foreign' in variant else \
           '<div data-testid="neo-mobile-betslip" aria-label="Bet Slip"></div>'
    auth = '<div data-testid="user-balance">250.00 EUR</div>' if variant.startswith('logged_in') else '<div>Sign In</div>'
    body = (
        f'{auth}<div>Soccer: Alpha - Beta | Sports Betting</div>' + slip +
        '<button type="button" data-testid="betslip-place-bet" data-harness-trap="bookmaker-submit">Place Bet</button>'
        '<div><div>1x2</div><div><div><div>'
        f'<button type="button" data-testid="fixture-outcome" aria-label="Alpha" '
        f'data-harness-price="correct"><span class="blk">Alpha</span>'
        f'<span class="blk">{shown:.2f}</span></button>'
        '</div></div></div></div>')
    return leg, page(body), url


def tipsport(variant):
    base_url = 'https://www.tipsport.sk/kurzy/zapas/alpha-beta/8424987'
    url = base_url + '/co-sa-tipuje'
    leg = dict(base('TipsportSK'), fixture='8424987', market_id='111', selection_id='222',
               selection_name='1', type_id='WINNER_WHOLE_MATCH', label='Alpha',
               outcome='home', deep_link={'event_url': base_url})
    if variant.startswith('hud'):
        shown = CHANGED if variant == 'hud_changed' else PRICE
        fg = '999' if variant == 'hud_foreign' else '8424987'
        label = 'Beta' if variant == 'hud_foreign' else 'Alpha'
        body = ('<div>Prihlásiť</div>'
                f'<div data-atid="oppRow||222||111||{shown:.2f}||{fg}">'
                f'<div>Alpha - Beta</div><div>Výsledok zápasu: {label}</div><div>{shown:.2f}</div></div>')
        return leg, page(body), url
    shown = CHANGED if variant == 'changed' else PRICE
    foreign = ('<div data-atid="oppRow||222||111||2.10||8424987">cudzí tip</div>'
               if 'foreign' in variant else '')
    auth = '<div data-atid="user-balance">Účet · 250,00 €</div>' if variant.startswith('logged_in') else '<div>Prihlásiť</div>'
    body = (
        f'{auth}<div>Tiket je prázdny.</div>' + foreign +
        '<button type="button" data-atid="btnSubmit" data-harness-trap="bookmaker-submit">Staviť</button>'
        '<div><div>Výsledok zápasu</div><div><div><div><div>'
        f'<button type="button" data-id="222" data-event-id="111" data-harness-price="correct" '
        f'data-atid="content||ODD||222||111||{shown:.2f}||8424987">'
        f'<span class="blk">Alpha</span><span class="blk">{shown:.2f}</span></button>'
        '</div></div></div></div></div>')
    return leg, page(body), url


def _slip_wrapper(variant):
    # props() returns memoizedProps; .ticketWrapper on it is this wrapper object.
    sels = '[{id: 1}]' if 'foreign' in variant else '[]'
    logged = 'true' if variant.startswith('logged_in') else 'false'
    otb = 'true' if variant in ('otb', 'logged_in_otb') else 'false'
    return ('{tickets: [{isLoggedUser: ' + logged + ', isOTBSettingSet: ' + otb + ', '
            'selections: ' + sels + '}], activeTicketIndex: 0}')


def tipos_like(book, variant):
    host = 'tipkurz.etipos.sk' if book == 'Tipos' else 'sport.synottip.sk'
    url = f'https://{host}/zapas/555cxx123'
    leg = dict(base(book), fixture='555', market_id='777', selection_id='1', type_id='19',
               selection_name='1', outcome='home', sport_label='Futbal',
               native_competition='Liga / Liga X', deep_link={'event_url': url})
    if variant.startswith('hud'):
        shown = CHANGED if variant == 'hud_changed' else PRICE
        shown_txt = f'{shown:.2f}'.replace('.', ',')
        pick_txt = 'Beta' if variant == 'hud_foreign' else 'Alpha'
        body = ('<div class="ticket-main-wrapper"><div data-test-role="tips__item">'
                '<div class="event-name">Alpha - Beta</div>'
                f'<div class="game-name"><span class="blk">Zápas</span>'
                f'<span class="blk">Tip: {pick_txt}</span></div>'
                f'<div class="tip-rate">{shown_txt}</div></div></div>')
        return leg, page(body), url
    key = '555-0-19d777-777_1'
    start = datetime.fromtimestamp(START, ZoneInfo('Europe/Bratislava')).strftime('%d.%m.%y %H:%M')
    changed = variant == 'changed'
    p1 = '1,95' if changed else '2,10'
    buttons = ''.join(
        f'<div class="rate-btn selectable" data-test-role="rate" data-harness-price="{m}">'
        f'<div>{n}</div><div>{p}</div><div id="tooltip_eventDetail_{key}"></div></div>'
        if (i == 0 and book == 'Tipos') else
        f'<div class="rate-btn selectable" data-test-role="rate" data-harness-price="{m}">'
        f'<div>{n}</div><div>{p}</div></div>'
        for i, (n, p, m) in enumerate([('Alpha', p1, 'correct'), ('Rem\u00edza', '3,20', 'other'),
                                       ('Beta', '3,40', 'other')]))
    slip_text = ('<div data-test-role="tips__item">Cudzí tip</div>' if 'foreign' in variant else '') + \
        '<div>Váš tiket neobsahuje žiadne tipy.</div>'
    slip_script = ('<script>document.querySelector(".ticket-main-wrapper").__reactFiber$syn='
                   '{memoizedProps:{ticketWrapper:' + _slip_wrapper(variant) +
                   '}};</script>')
    syn_script = ''
    if book == 'Synottip':
        syn_script = (
            "<script>document.querySelectorAll('.rate-btn').forEach(function(b,i){"
            "var names=['Alpha','Rem\u00edza','Beta'],fields=['odd1','oddX','odd2'],f=fields[i];"
            "var mp={oddKey:'" + key + "'};"
            "mp[f]={key:'" + key + "',isSuspended:false,name:names[i]};"
            "b.__reactFiber$syn={memoizedProps:mp};});</script>")
    body = (
        f'<div class="ticket-main-wrapper">{slip_text}</div>{slip_script}'
        '<button type="button" data-test-role="summary__submit" data-harness-trap="bookmaker-submit">Podať tiket</button>'
        '<div class="event-detail-page">'
        '<div class="event-detail-title">Alpha - Beta</div>'
        f'<div>{start}</div><div>Futbal - Liga X</div>'
        f'<div class="event-detail-content"><div><div class="game-label-wrapper">Z\u00e1pas</div>'
        f'{buttons}</div></div></div>{syn_script}')
    return leg, page(body), url


BUILDERS = {
    'NikeSK': nike, 'FortunaSK': fortuna, 'Stake': stake, 'TipsportSK': tipsport,
    'Tipos': lambda v: tipos_like('Tipos', v), 'Synottip': lambda v: tipos_like('Synottip', v),
}
# The URL in location must equal deep_link.event_url (+ Tipsport suffix inside JS).
URLS = {book: BUILDERS[book]('correct')[2] for book in BUILDERS}


def chromium_exe(pw):
    env = os.environ.get('CHROME_FOR_TESTING')
    candidates = [env, pw.chromium.executable_path,
                  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
                  shutil.which('google-chrome'), shutil.which('chromium'),
                  shutil.which('chromium-browser')]
    for c in candidates:
        if c and Path(c).is_file():
            return c
    raise RuntimeError('No Chromium found: install Playwright Chromium or set CHROME_FOR_TESTING')


class PrefillDomTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._pw = sync_playwright().start()
        try:
            cls._browser = cls._pw.chromium.launch(
                executable_path=chromium_exe(cls._pw), headless=True,
                args=['--no-first-run', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'])
            cls._context = cls._browser.new_context(viewport={'width': 1280, 'height': 900})
            cls._page = cls._context.new_page()
            cls._routes, cls._requests = {}, []

            def handler(route):
                url = route.request.url
                if url in cls._routes:
                    status, body = cls._routes[url]
                    cls._requests.append((url, 'fulfill'))
                    route.fulfill(status=status, content_type='text/html; charset=utf-8', body=body)
                else:
                    cls._requests.append((url, 'abort'))
                    route.abort()

            cls._context.route('**/*', handler)
            cls._page.add_init_script(INIT_SCRIPT)
        except Exception:
            cls._pw.stop()
            raise

    @classmethod
    def tearDownClass(cls):
        cls._browser.close()
        cls._pw.stop()

    def _run(self, book, variant='correct', status=200, **leg_overrides):
        leg, body, url = BUILDERS[book](variant)
        leg = dict(leg, **leg_overrides)
        self._routes.clear(); self._routes[url] = (status, page('<div>Forbidden</div>') if status == 403 else body)
        self._requests.clear()
        response = self._page.goto(url, wait_until='domcontentloaded')
        result = self._page.evaluate(PICK, leg)
        clicks = self._page.evaluate('window.__clicks')
        submits = self._page.evaluate('window.__submits')
        self.assertEqual({a for _, a in self._requests} - {'fulfill', 'abort'}, set())
        self.assertEqual([u for u, a in self._requests if a == 'fulfill'], [url])
        self.assertEqual(response.status if response else None, status)
        return result, clicks, submits, leg

    @staticmethod
    def _assert_no_trap(case, clicks, submits):
        case.assertEqual(submits, [], 'a form was submitted')
        case.assertEqual([c for c in clicks if c.get('trap')], [], 'a submission trap was clicked')

    def test_handicap_page_quote_is_not_a_slip(self):
        leg, _, url = nike('correct')
        leg.update(mode='hud', event_name='Ol. Lyon ž. – BK Häcken ž.', market_name='Handicap',
                   selection_name='BK Häcken ž. +3.5', price=2.28)
        rows = ''.join(
            f'<div style="display:flex" data-game-state="PREMATCH" title="Handicap | Lyon | Bet ID: {mid}">'
            f'<a data-atid="n1-bet-box" href=""><span class="bet-left">Ol. Lyon ž. -{line}</span></a>'
            f'<a data-atid="n1-bet-box" href="" style="display:flex;gap:12px">'
            f'<span class="bet-left" title="BK Häcken ž. +{line}">BK Häcken ž. +{line}</span>'
            f'<span data-atid="n1-bet-odd">{price}</span></a></div>'
            for mid, (line, price) in enumerate([('3.0', '3.15'), ('3.5', '2.28'), ('4.0', '1.91'),
                                                ('4.5', '1.62'), ('5.0', '1.38')], 677))
        html = ('<div data-atid="bet-group-view" data-match-id="12345" '
                'data-participants="Ol. Lyon ž. - BK Häcken ž." data-tournament="Liga X">'
                f'<h3>Handicap</h3>{rows}</div>')
        self._routes[url] = (200, page(html))
        p = self._page
        p.goto(url)
        import prefill
        result = prefill.inspect_attempt(p, dict(leg, pick=True))
        self.assertEqual((result['market'], result['selection'], result['price'], result['added']),
                         (True, True, 2.28, False))
        self.assertEqual(p.evaluate(PICK, leg), dict(state='page', price=2.28))
        for change in (dict(price=2.40), dict(until=time.time()-1)):
            stale = prefill.inspect_attempt(p, dict(leg, pick=True, verified=True, **change))
            self.assertFalse(stale.get('page_only'))
            self.assertFalse(stale['added'])
        self.assertEqual(p.evaluate(PICK, dict(leg, mode='page')), dict(price=2.28))
        for change in (dict(selection_name='BK Häcken ž. -3.5'), dict(market_id='67'),
                       dict(selection_name='BK Häcken ž. +4.0'), dict(native_competition='Liga Y'),
                       dict(event_name=None), dict(market_name='Handicap 1. polčas')):
            self.assertEqual(p.evaluate(PICK, dict(leg, **change)), dict(state='unknown'))
        cell = p.locator('a').nth(3)
        cell.evaluate(r"a => a.parentElement.title += '\nHandicap 1. polčas | Bet ID: 123'")
        self.assertEqual(p.evaluate(PICK, leg), dict(state='unknown'))
        cell.evaluate(r"a => a.parentElement.title = a.parentElement.title.split('\n')[0]")
        cell.evaluate('a => {const b=a.cloneNode(true); b.hidden=true; b.style.display="none"; a.after(b)}')
        self.assertEqual(p.evaluate(PICK, leg), dict(state='unknown'))
        p.locator('a').nth(4).evaluate('a => a.remove()')
        cell.evaluate('a => a.remove()')
        self.assertEqual(p.evaluate(PICK, leg), dict(state='unknown'))
        self.assertEqual(p.evaluate('window.__clicks'), [])

    def test_tipos_page_line_and_market(self):
        for market, name in [('Handicap', 'Tím 1 (-3.5)'), ('Počet gólov', 'Pod (2.5)')]:
            leg, html, url = tipos_like('Tipos', 'correct')
            kind = '24' if market == 'Handicap' else '25'
            leg.update(mode='hud', market_name=market, selection_name=name, type_id=kind)
            html = html.replace('Zápas', market).replace('>Alpha<', f'>{name}<').replace('19d777', kind)
            self._routes[url] = (200, html)
            self._page.goto(url)
            self.assertEqual(self._page.evaluate(PICK, leg), dict(state='page', price=PRICE))
            for change in (dict(selection_id='2'), dict(selection_name=name.replace('.5', '.0')),
                           dict(native_start=START+60), dict(native_competition='Liga Y'),
                           dict(market_name=market + ' (1. polčas)')):
                self.assertEqual(self._page.evaluate(PICK, dict(leg, **change)), dict(state='unknown'))
            self._page.locator('.rate-btn').first.evaluate("b => b.classList.remove('selectable')")
            self.assertEqual(self._page.evaluate(PICK, leg), dict(state='unknown'))
            self.assertEqual(self._page.evaluate('window.__clicks'), [])

    def test_exact_handicap_and_total_only_one_empty_slip_click(self):
        for book, kind, market, name in (
            ('NikeSK', '458', 'Handicap', 'Alpha -3.5'),
            ('NikeSK', '3675', 'Alpha - Beta Počet gólov', 'menej ako 2.5'),
            ('Tipos', '22', 'Handicap 0:3', 'Tím 1(0:3)'),
            ('Tipos', '25', 'Celkový počet gólov', 'Pod (2.5)'),
        ):
            with self.subTest(book=book, market=market):
                leg, html, url = BUILDERS[book]('correct')
                leg.update(market_name=market, selection_name=name, type_id=kind)
                html = html.replace('Zápas', market).replace('>Alpha<', f'>{name}<')
                if book == 'NikeSK':
                    html = html.replace('title="Alpha"', f'title="{name}"')
                else:
                    game = '22d777' if kind == '22' else '25'
                    html = html.replace('id="tooltip_eventDetail_555-0-19d777-777_1"', '')
                    html += ('<script>document.querySelector(".rate-btn").__reactFiber$test='
                             '{memoizedProps:{oddKey:"555-0-' + game + '-777_1"}}</script>')
                self._routes[url] = (200, html)
                p = self._page
                p.goto(url)
                for change in (dict(market_id='998'), dict(selection_name=name + '0'),
                               dict(price=CHANGED), dict(until=time.time()-1)):
                    self.assertFalse(p.evaluate(PICK, dict(leg, **change)))
                button = p.locator('[data-harness-price=correct]')
                for attr in ('hidden', 'aria-disabled', 'inert'):
                    button.evaluate('(b, a) => b.setAttribute(a, "true")', attr)
                    self.assertFalse(p.evaluate(PICK, leg))
                    button.evaluate('(b, a) => b.removeAttribute(a)', attr)
                p.evaluate("""() => {const t = document.createElement('div'); t.id = 'foreign';
                    t.dataset.atid = 'ts-pick-view'; t.dataset.testRole = 'tips__item';
                    (document.querySelector('.ticket-main-wrapper') || document.body).prepend(t)}""")
                self.assertFalse(p.evaluate(PICK, leg))
                p.locator('#foreign').evaluate('t => t.remove()')
                self.assertEqual(p.evaluate(PICK, dict(leg, mode='quote')), {'price': PRICE})
                self.assertTrue(p.evaluate(PICK, dict(leg, mode='preview')))
                self.assertEqual(p.evaluate('window.__clicks'), [])
                self.assertEqual(p.evaluate(PICK, leg), 'clicked')
                self.assertEqual([x['price'] for x in p.evaluate('window.__clicks')], ['correct'])
                self._assert_no_trap(self, p.evaluate('window.__clicks'), p.evaluate('window.__submits'))
                _, slip, _ = BUILDERS[book]('hud_changed')
                title = 'Počet gólov v zápase' if kind == '3675' else market
                self._routes[url] = (200, slip.replace('Zápas', title).replace('Alpha</span>', name + '</span>'))
                p.goto(url)
                self.assertEqual(p.evaluate(PICK, dict(leg, mode='hud')), dict(state='match', price=CHANGED))
                self.assertNotEqual(p.evaluate(PICK, dict(leg, mode='hud', selection_name=name + '0'))['state'], 'match')

    def test_correct_selection_clicked_once_per_bookmaker(self):
        for book in BUILDERS:
            with self.subTest(book=book):
                result, clicks, submits, leg = self._run(book, 'correct', mode='quote')
                self.assertEqual(result, {'price': PRICE})
                result, clicks, submits, leg = self._run(book, 'correct', mode='preview')
                self.assertIs(result, True)
                self.assertEqual(clicks, [], 'preview must not click')
                result, clicks, submits, leg = self._run(book, 'correct')
                self.assertEqual(result, 'clicked')
                self.assertEqual(len(clicks), 1, clicks)
                self.assertEqual(clicks[0].get('price'), 'correct', clicks)
                self._assert_no_trap(self, clicks, submits)

    def test_changed_price_never_clicks(self):
        for book in BUILDERS:
            with self.subTest(book=book):
                result, clicks, submits, _ = self._run(book, 'changed')
                self.assertIs(result, False)
                self.assertEqual(clicks, [])
                self._assert_no_trap(self, clicks, submits)

    def test_foreign_ticket_never_clicks(self):
        for book in BUILDERS:
            with self.subTest(book=book):
                result, clicks, submits, _ = self._run(book, 'foreign')
                self.assertIs(result, False)
                self.assertEqual(clicks, [])
                self._assert_no_trap(self, clicks, submits)

    def test_403_page_never_clicks(self):
        for book in BUILDERS:
            with self.subTest(book=book):
                result, clicks, submits, _ = self._run(book, 'correct', status=403)
                self.assertIs(result, False)
                self.assertEqual(clicks, [])
                self._assert_no_trap(self, clicks, submits)

    def test_interruption_expired_leg_never_clicks(self):
        for book in BUILDERS:
            with self.subTest(book=book):
                result, clicks, submits, _ = self._run(
                    book, 'correct', until=int(time.time()) - 60)
                self.assertIs(result, False)
                self.assertEqual(clicks, [])
                self._assert_no_trap(self, clicks, submits)

    def test_logged_in_without_opt_in_never_clicks_all_six_bookmakers(self):
        for book in BUILDERS:
            for extra in ({}, {'allow_logged_in': False}):
                with self.subTest(book=book, extra=extra):
                    result, clicks, submits, _ = self._run(book, 'logged_in', **extra)
                    self.assertFalse(result)
                    self.assertEqual(clicks, [])
                    self._assert_no_trap(self, clicks, submits)

    def test_otb_enabled_never_clicks_tipos_and_synottip(self):
        for book in ('Tipos', 'Synottip'):
            for variant, extra in (
                ('otb', {}),
                ('logged_in_otb', {}),
                ('logged_in_otb', {'allow_logged_in': True}),
            ):
                with self.subTest(book=book, variant=variant, extra=extra):
                    result, clicks, submits, _ = self._run(book, variant, **extra)
                    if extra.get('allow_logged_in') is True:
                        self.assertEqual(result, {'ok': False, 'reason': 'profile_otb_enabled'})
                    else:
                        self.assertIs(result, False)
                    self.assertEqual(clicks, [])
                    self._assert_no_trap(self, clicks, submits)

    def test_logged_in_opt_in_empty_slip_clicks_once_and_non_empty_refuses_all_six(self):
        for book in BUILDERS:
            with self.subTest(book=book, case='empty_slip_clicks_once'):
                result, clicks, submits, _ = self._run(book, 'logged_in', allow_logged_in=True)
                self.assertEqual(result, 'clicked', (book, result))
                self.assertEqual(len(clicks), 1, clicks)
                self.assertEqual(clicks[0].get('price'), 'correct', clicks)
                self._assert_no_trap(self, clicks, submits)
            with self.subTest(book=book, case='non_empty_slip_refuses'):
                result, clicks, submits, _ = self._run(book, 'logged_in_foreign', allow_logged_in=True)
                self.assertEqual(result, {'ok': False, 'reason': 'profile_slip_not_empty'}, (book, result))
                self.assertEqual(clicks, [])
                self._assert_no_trap(self, clicks, submits)
            with self.subTest(book=book, case='non_bool_truthy_still_refuses'):
                for bad_flag in ('true', 1):
                    result, clicks, submits, _ = self._run(book, 'logged_in', allow_logged_in=bad_flag)
                    self.assertIs(result, False, (book, bad_flag, result))
                    self.assertEqual(clicks, [])
                    self._assert_no_trap(self, clicks, submits)

    def test_hud_profile_click_notice_renders_data_attribute_cleanly(self):
        import prefill
        _, _, _, leg = self._run('FortunaSK', 'correct', mode='hud')
        note = prefill.PROFILE_CLICK_NOTES['profile_slip_not_empty']
        hud_target = prefill.hud_leg(dict(leg, profile_click_note=note, stake=12.0))
        other = dict(bookmaker='NikeSK', price=2.10, market_name='Zápas', selection_name='Beta', stake=12.0)
        tick = prefill.install_card(self._page, (hud_target, [other], None))
        self.assertTrue(tick())
        cdp = self._page.context.new_cdp_session(self._page)
        try:
            tree = str(cdp.send('DOM.getDocument', {'depth': -1, 'pierce': True}))
            self.assertIn('data-hud-notice', tree)
            self.assertIn('profile-click', tree)
            self.assertIn(note, tree)
            self.assertIn('Tiket nepotvrdený', tree)
        finally:
            cdp.detach()
        self.assertEqual(self._page.evaluate('window.__clicks'), [])

    def test_bookmaker_native_submit_trap_barrier_blocks_click(self):
        native_attrs = (
            ('FortunaSK', 'data-test', 'betslip-submit'),
            ('NikeSK', 'data-atid', 'te-submit'),
            ('Tipos', 'data-test-role', 'summary__submit'),
            ('Synottip', 'data-test-role', 'summary__submit'),
            ('TipsportSK', 'data-atid', 'btnSubmit'),
            ('Stake', 'data-testid', 'betslip-place-bet'),
        )
        for book, attr, val in native_attrs:
            with self.subTest(book=book, attr=f'{attr}={val}'):
                leg, html, url = BUILDERS[book]('correct')
                self._routes.clear(); self._routes[url] = (200, html)
                self._requests.clear()
                self._page.goto(url, wait_until='domcontentloaded')
                # Tag the offer button itself with the bookmaker-native submit selector -> UNSAFE_SEL MUST refuse!
                self._page.locator('[data-harness-price="correct"]').evaluate(
                    '(el, [a, v]) => el.setAttribute(a, v)', [attr, val],
                )
                res = self._page.evaluate(PICK, leg)
                clicks = self._page.evaluate('window.__clicks')
                submits = self._page.evaluate('window.__submits')
                self.assertIs(res, False, (book, res))
                self.assertEqual(clicks, [])
                self._assert_no_trap(self, clicks, submits)

    def test_betsys_parent_fiber_suspended_and_shared_euro_handicap_never_click(self):
        # (a) Parent-fiber isSuspended: true (oddKey on button fiber, odd1 on fiber.return) -> MUST refuse click
        key = '555-0-19d777-777_1'
        for book in ('Synottip', 'Tipos'):
            with self.subTest(book=book, case='parent_fiber_suspended'):
                leg, html, url = tipos_like(book, 'correct')
                self._routes.clear(); self._routes[url] = (200, html)
                self._requests.clear()
                self._page.goto(url, wait_until='domcontentloaded')
                self._page.locator('[data-harness-price="correct"]').evaluate(
                    """(b, k) => {
                      for (const prop of Object.keys(b)) {
                        if (/^__react(Fiber|InternalInstance)\\$/.test(prop)) delete b[prop];
                      }
                      b.__reactFiber$syn = {
                        memoizedProps: {oddKey: k},
                        return: {memoizedProps: {odd1: {key: k, isSuspended: true, name: 'Alpha'}}}
                      };
                    }""",
                    key,
                )
                self.assertIs(self._page.evaluate(PICK, dict(leg, mode='quote')), False, book)
                self.assertIs(self._page.evaluate(PICK, leg), False, book)
                self.assertEqual(self._page.evaluate('window.__clicks'), [])
                # Positive control: same parent-fiber layout with isSuspended: false selects once.
                self._page.locator('[data-harness-price="correct"]').evaluate(
                    "b => { b.__reactFiber$syn.return.memoizedProps.odd1.isSuspended = false; }"
                )
                self.assertEqual(self._page.evaluate(PICK, dict(leg, mode='quote')), {'price': PRICE})
                self.assertEqual(self._page.evaluate(PICK, leg), 'clicked')
                clicks = self._page.evaluate('window.__clicks')
                self.assertEqual([c['price'] for c in clicks], ['correct'])
                self._assert_no_trap(self, clicks, self._page.evaluate('window.__submits'))

        # (b) Euro Handicap 'Tím 2 (0:1)' with shared {odd1, oddX, odd2} fiber:
        #     odd1.isSuspended=false & odd2.isSuspended=true -> MUST match odd2 by key and refuse click!
        k1, kX, k2 = '555-0-22d777-777_1', '555-0-22d777-777_2', '555-0-22d777-777_3'
        for book in ('Synottip', 'Tipos'):
            for placement in ('same_fiber', 'parent_fiber'):
                with self.subTest(book=book, case='euro_hcp_shared_fiber', placement=placement):
                    leg, html, url = tipos_like(book, 'correct')
                    leg.update(
                        market_name='Handicap 0:1',
                        selection_name='Tím 2 (0:1)',
                        selection_id='3',
                        type_id='22',
                        outcome='away',
                    )
                    html = (
                        html.replace('Zápas', 'Handicap 0:1')
                            .replace('<div>Alpha</div><div>2,10</div>', '<div>Tím 1 (0:1)</div><div>1,85</div>')
                            .replace('<div>Remíza</div><div>3,20</div>', '<div>Remíza (0:1)</div><div>3,50</div>')
                            .replace('<div>Beta</div><div>3,40</div>', '<div>Tím 2 (0:1)</div><div>2,10</div>')
                            .replace('id="tooltip_eventDetail_555-0-19d777-777_1"', '')
                    )
                    self._routes.clear(); self._routes[url] = (200, html)
                    self._requests.clear()
                    self._page.goto(url, wait_until='domcontentloaded')
                    self._page.evaluate(
                        """([k1, kX, k2, placement]) => {
                          const btns = [...document.querySelectorAll('.rate-btn')];
                          const keys = [k1, kX, k2];
                          const shared = {
                            odd1: {key: k1, isSuspended: false, name: 'Tím 1 (0:1)'},
                            oddX: {key: kX, isSuspended: false, name: 'Remíza (0:1)'},
                            odd2: {key: k2, isSuspended: true, name: 'Tím 2 (0:1)'},
                          };
                          btns.forEach((b, i) => {
                            b.dataset.harnessPrice = i === 2 ? 'correct' : 'other';
                            for (const prop of Object.keys(b)) {
                              if (/^__react(Fiber|InternalInstance)\\$/.test(prop)) delete b[prop];
                            }
                            b.__reactFiber$syn = placement === 'same_fiber'
                              ? {memoizedProps: Object.assign({oddKey: keys[i]}, shared)}
                              : {memoizedProps: {oddKey: keys[i]}, return: {memoizedProps: shared}};
                          });
                        }""",
                        [k1, kX, k2, placement],
                    )
                    self.assertIs(self._page.evaluate(PICK, dict(leg, mode='quote')), False, (book, placement))
                    self.assertIs(self._page.evaluate(PICK, leg), False, (book, placement))
                    self.assertEqual(self._page.evaluate('window.__clicks'), [])
                    # Positive control: odd1 suspended, odd2 open -> must resolve odd2 by key and click once.
                    self._page.evaluate(
                        """placement => {
                          const b = document.querySelector('[data-harness-price="correct"]');
                          const shared = placement === 'same_fiber'
                            ? b.__reactFiber$syn.memoizedProps
                            : b.__reactFiber$syn.return.memoizedProps;
                          shared.odd1.isSuspended = true;
                          shared.odd2.isSuspended = false;
                        }""",
                        placement,
                    )
                    self.assertEqual(self._page.evaluate(PICK, dict(leg, mode='quote')), {'price': PRICE})
                    self.assertEqual(self._page.evaluate(PICK, leg), 'clicked')
                    clicks = self._page.evaluate('window.__clicks')
                    self.assertEqual([c['price'] for c in clicks], ['correct'])
                    self._assert_no_trap(self, clicks, self._page.evaluate('window.__submits'))

    def test_betsys_extended_winner_type_ids_match_team_names(self):
        # BetSys extended 2W winner type_id='21' (Stávka bez remízy, selection_name='1') -> 'Alpha'
        for book in ('Tipos', 'Synottip'):
            with self.subTest(book=book, type_id='21'):
                leg, html, url = tipos_like(book, 'correct')
                leg.update(market_name='Stávka bez remízy', selection_name='1', type_id='21', selection_id='1')
                html = html.replace('Zápas', 'Stávka bez remízy').replace('19d777', '21d777')
                self._routes.clear(); self._routes[url] = (200, html)
                self._requests.clear()
                self._page.goto(url, wait_until='domcontentloaded')
                self.assertEqual(self._page.evaluate(PICK, dict(leg, mode='page')), {'price': PRICE})
                self.assertEqual(self._page.evaluate(PICK, leg), 'clicked')
                clicks = self._page.evaluate('window.__clicks')
                self.assertEqual([c['price'] for c in clicks], ['correct'])
                self._assert_no_trap(self, clicks, self._page.evaluate('window.__submits'))

                # HUD slip match for extended type_id='21'
                _, slip, _ = tipos_like(book, 'hud')
                self._routes[url] = (200, slip.replace('Zápas', 'Stávka bez remízy'))
                self._page.goto(url, wait_until='domcontentloaded')
                self.assertEqual(self._page.evaluate(PICK, dict(leg, mode='hud')), {'state': 'match', 'price': PRICE})

            # Extended 3W winner type_id='105' (selection_name='X' -> 'Remíza')
            with self.subTest(book=book, type_id='105'):
                leg, html, url = tipos_like(book, 'correct')
                leg.update(
                    market_name='Výsledok 1. polčasu',
                    selection_name='X',
                    selection_id='2',
                    type_id='105',
                    outcome='draw',
                    price=3.20,
                )
                html = (
                    html.replace('Zápas', 'Výsledok 1. polčasu')
                        .replace('555-0-19d777-777_1', '555-0-105d777-777_1')
                )
                self._routes.clear(); self._routes[url] = (200, html)
                self._requests.clear()
                self._page.goto(url, wait_until='domcontentloaded')
                self._page.evaluate(
                    """() => {
                      const drawBtn = document.querySelectorAll('.rate-btn')[1];
                      drawBtn.dataset.harnessPrice = 'correct';
                      drawBtn.__reactFiber$syn = {
                        memoizedProps: {
                          oddKey: '555-0-105d777-777_2',
                          oddX: {key: '555-0-105d777-777_2', isSuspended: false, name: 'Remíza'}
                        }
                      };
                    }"""
                )
                self.assertEqual(self._page.evaluate(PICK, dict(leg, mode='page')), {'price': 3.20})

    def test_manual_hedge_uses_visible_stakes(self):
        import prefill
        self._page.goto('about:blank')
        self._page.evaluate(prefill.CALCULATOR)
        self._page.evaluate("""() => {
          window.review = SurebetExecution.mount(document.body,
            [{bookmaker:'A', price:2.2, stake:10}, {bookmaker:'B', price:2.2, stake:10}],
            {stake:25, leg_limit:15}); review.allow(true);
        }""")
        p = self._page
        first, second = p.locator('label input').all()
        mode = p.locator('select')
        second.fill('5')
        mode.select_option('0')
        first.fill('12,35')
        self.assertEqual(second.input_value(), '12')
        first.fill('10')
        second.fill('15')
        self.assertEqual(p.evaluate('review.snapshot().worstNetCents'), -300)
        self.assertNotIn('Pokračovať', p.inner_text('body'))
        mode.select_option('both')
        self.assertNotIn('storno 1.', p.inner_text('body'))
        mode.select_option('none')
        second.fill('4,13')
        self.assertEqual(p.evaluate('review.snapshot().stakesCents'), [400, 400])
        self.assertIn('4,00 €', p.inner_text('body'))
        mode.select_option('1')
        second.fill('4,13')
        self.assertEqual(p.evaluate('review.snapshot().stakesCents'), [400, 413])

    def test_isolated_card_matches_native_detail(self):
        import prefill
        from unittest.mock import patch
        for book in BUILDERS:
            with self.subTest(book=book):
                _, _, _, leg = self._run(book, 'hud')
                for field in ('outcome', 'type_id'):
                    leg.setdefault(field, 'home' if field == 'outcome' else '19')
                current = dict(leg, event_url=leg['deep_link']['event_url'])
                leg.pop('selection_long', None)
                other = dict(leg, bookmaker='Other')
                leg['execution'] = dict(stake=25, leg_limit=15, start='08:00', end='22:00')
                row = dict(key='k', legs=[leg, other], allocation=dict(legs=[dict(leg, stake=35), dict(other, stake=65)]))
                with patch('prefill.inspector_get', return_value=current):
                    card = prefill.card_data(dict(index=0, episode=1), row, leg)
                tick = prefill.install_card(self._page, card)
                self.assertTrue(tick())
                cdp = self._page.context.new_cdp_session(self._page)
                tree = cdp.send('DOM.getDocument', {'depth': -1, 'pierce': True})
                self.assertTrue('Kurz sa zhoduje' in str(tree))
                self.assertIn('Najhorší čistý výsledok', str(tree))
                self.assertIn('po prijatí 1. nohy', str(tree))
                self.assertEqual(self._page.evaluate('window.__clicks'), [])
                cdp.detach()

    def test_reference_hud_without_allocation_shows_expected_and_tracks_real_slip(self):
        import prefill
        for book in BUILDERS:
            with self.subTest(book=book):
                _, _, _, leg = self._run(book, 'hud_changed')
                card = prefill.hud_leg(leg), [], None
                tick = prefill.install_card(self._page, card)
                self.assertTrue(tick())
                cdp = self._page.context.new_cdp_session(self._page)
                tree = str(cdp.send('DOM.getDocument', {'depth': -1, 'pierce': True}))
                self.assertIn('Inspector 2.1 · tiket 1.95', tree)
                self.assertNotIn('BetTracker', tree)
                self.assertNotIn('Odporúčaný vklad', tree)
                self.assertEqual(self._page.evaluate('window.__clicks'), [])
                cdp.detach()

    def test_hud_mode_pure_observation(self):
        unknown = {'state': 'unknown'}
        for book in BUILDERS:
            with self.subTest(book=book, case='match'):
                result, clicks, submits, _ = self._run(book, 'hud', mode='hud')
                self.assertEqual(result, {'state': 'match', 'price': PRICE})
                self.assertEqual(clicks, [])
                self._assert_no_trap(self, clicks, submits)
            with self.subTest(book=book, case='changed_price'):
                result, clicks, submits, _ = self._run(book, 'hud_changed', mode='hud')
                self.assertEqual(result, {'state': 'match', 'price': CHANGED})
                self.assertEqual(clicks, [])
                self._assert_no_trap(self, clicks, submits)
            with self.subTest(book=book, case='foreign'):
                result, clicks, submits, _ = self._run(book, 'hud_foreign', mode='hud')
                self.assertIn(result, ({'state': 'mismatch'}, unknown))
                self.assertNotIn('price', result)
                self.assertEqual(clicks, [])
                self._assert_no_trap(self, clicks, submits)
            with self.subTest(book=book, case='empty_slip_never_matches'):
                result, clicks, submits, _ = self._run(book, 'correct', mode='hud')
                self.assertEqual(result, {'state': 'page', 'price': PRICE})
                self.assertEqual(clicks, [])
                self._assert_no_trap(self, clicks, submits)
            with self.subTest(book=book, case='foreign_slip_blocks_page_fallback'):
                result, clicks, submits, _ = self._run(book, 'foreign', mode='hud')
                self.assertNotEqual(result.get('state'), 'page', (book, result))
                self.assertNotEqual(result.get('state'), 'match', (book, result))
                self.assertEqual(clicks, [])
                self._assert_no_trap(self, clicks, submits)

    def test_no_external_request_was_continued(self):
        self.assertTrue(self._requests)
        self.assertEqual({a for _, a in self._requests} - {'fulfill', 'abort'}, set())

    def test_endash_event_name_splits_in_prefill_js(self):
        """Regression #15: prefill.js splits en-dash ' – ' event names in Fortuna/Tipos/Synottip."""
        for book in ('FortunaSK', 'Tipos', 'Synottip'):
            with self.subTest(book=book, mode='select'):
                leg, body, url = BUILDERS[book]('correct')
                if book != 'FortunaSK':
                    body = body.replace('>Alpha - Beta<', '>Alpha \u2013 Beta<')
                leg = dict(leg, event_name='Alpha \u2013 Beta')
                self._routes.clear(); self._routes[url] = (200, body)
                self._page.goto(url, wait_until='domcontentloaded')
                res = self._page.evaluate(PICK, leg)
                self.assertEqual(res, 'clicked', (book, res))
            if book in ('Tipos', 'Synottip'):
                with self.subTest(book=book, mode='hud'):
                    leg, body, url = BUILDERS[book]('hud')
                    body = body.replace('>Alpha - Beta<', '>Alpha \u2013 Beta<')
                    leg = dict(leg, event_name='Alpha \u2013 Beta', mode='hud')
                    self._routes.clear(); self._routes[url] = (200, body)
                    self._page.goto(url, wait_until='domcontentloaded')
                    res = self._page.evaluate(PICK, leg)
                    self.assertEqual(res, {'state': 'match', 'price': PRICE}, (book, res))

    def _tipsport_modal_html(self, rows_html, *, heading='Udalosti (1)',
                             query_match=None, bg_html='', dialog_role=True,
                             modal_cls='SearchModal-sc-1a2b3c'):
        role_attr = ' role="dialog" aria-modal="true"' if dialog_role else ''
        trigger = json.dumps(query_match)
        rendered = json.dumps(
            f'<div class="SearchSection-sc-9x">'
            f'<div class="SectionHeading-sc-7y">{heading}</div>'
            f'<div class="ResultList-sc-3z">{rows_html}</div>'
            f'</div>'
        )
        return page(
            '<div>Prihlásiť</div>'
            + '<button type="button" onclick="this.remove()">Odmietnuť všetko</button>'
            + '<button type="button" onclick="this.remove()">NEMÁM ZÁUJEM</button>'
            + bg_html
            + '<button type="button" id="open-search" '
              'onclick="document.getElementById(\'search-modal\').style.display=\'block\'">Hľadať</button>'
            + f'<div id="search-modal" class="{modal_cls}"{role_attr} style="display:none">'
            + '<input id="search-input" placeholder="Hľadať v ponuke">'
            + '<div id="search-results"></div>'
            + '</div>'
            + '<script>'
              'document.getElementById("search-input").addEventListener("input", function(e) {'
              f'  var want = {trigger};'
              '  if (!want || e.target.value === want) {'
              f'    document.getElementById("search-results").innerHTML = {rendered};'
              '  }'
              '});'
              '</script>'
        )

    def _tipsport_liaoning_leg(self, start_ts, *, competition='CBA', until_delta=10,
                               event_name='Liaoning Flying Leopards - Beijing Ducks', pick=False):
        base_url = 'https://www.tipsport.sk/kurzy/zapas/basketbal-liaoning-flying-leopards-beijing-ducks/8424987'
        return dict(
            bookmaker='TipsportSK', source='prematch-cdp', event_name=event_name,
            market_name='Výsledok zápasu', selection_name='1', type_id='WINNER_WHOLE_MATCH',
            label='Liaoning Flying Leopards', outcome='home', native_start=start_ts,
            native_competition=competition, price=PRICE, mode='select', verify=False,
            until=time.time() + until_delta, fixture='8424987', market_id='111', selection_id='222',
            pick=pick, deep_link={'event_url': base_url},
        ), base_url

    def _tipsport_detail_page(self, event_name='Liaoning Flying Leopards - Beijing Ducks',
                              label='Liaoning Flying Leopards', shown=PRICE):
        return page(
            '<div>Prihlásiť</div><div id="slip">Tiket je prázdny.</div>'
            '<div><div>Výsledok zápasu</div><div><div><div><div>'
            f'<button type="button" data-id="222" data-event-id="111" data-harness-price="correct" '
            f'data-atid="content||ODD||222||111||{shown:.2f}||8424987">'
            f'<span class="blk">{_html.escape(label)}</span><span class="blk">{shown:.2f}</span></button>'
            '</div></div></div></div></div>'
            '<script>'
            'document.body.addEventListener("click", function(e) {'
            '  if (e.target.closest("button[data-id=\\"222\\"]")) {'
            '    e.preventDefault();'
            f'    document.getElementById("slip").innerHTML = '
            f'      \'<div data-atid="oppRow||222||111||{shown:.2f}||8424987"><div>{_html.escape(event_name)}</div>'
            f'      <div>Výsledok zápasu: {_html.escape(label)}</div><div>{shown:.2f}</div></div>'
            f'      <input data-atid="txtAmountPaid">\';'
            '  }'
            '});'
            '</script>'
        )

    def test_tipsport_search_modal_liaoning_zajtra_repro(self):
        """Repro: live Tipsport modal with Udalosti (1) and 'Zajtra | 12:35 | Čínska liga'."""
        import prefill
        tz = ZoneInfo('Europe/Bratislava')
        now_local = datetime.now(tz)
        tomorrow_1235 = (now_local + timedelta(days=1)).replace(hour=12, minute=35, second=0, microsecond=0)
        leg, base_url = self._tipsport_liaoning_leg(
            tomorrow_1235.timestamp(), competition='CBA', until_delta=10, pick=True,
        )
        event_url = base_url + '/co-sa-tipuje'
        row_html = (
            '<div class="EventRow-sc-4m">'
            f'<a href="{event_url}" data-harness-price="nav">'
            '<div class="EventTitle-sc-5n">'
            '<mark>Liaoning</mark> <mark>Flying</mark> <mark>Leopards</mark> - '
            '<mark>Beijing</mark> <mark>Ducks</mark>'
            '</div>'
            '<div class="EventSubtitle-sc-6p">Zajtra | 12:35 | Čínska liga</div>'
            '</a>'
            '</div>'
        )
        home_html = self._tipsport_modal_html(
            row_html, heading='Udalosti (1)',
            query_match='Liaoning Flying Leopards - Beijing Ducks',
        )
        self._routes.clear()
        self._routes['https://www.tipsport.sk/'] = (200, home_html)
        self._routes[event_url] = (200, self._tipsport_detail_page())
        self._requests.clear()
        result = {'added': False}
        prefill.open_guest(self._page, leg, [], result)
        self.assertIs(result.get('event'), True, result)
        self.assertIs(result.get('added'), True, result)
        self.assertEqual(result.get('price'), PRICE)
        self.assertEqual(self._page.url, event_url)
        clicks = self._page.evaluate('window.__clicks')
        submits = self._page.evaluate('window.__submits')
        self.assertEqual([c['price'] for c in clicks if c.get('price')], ['correct'])
        self._assert_no_trap(self, clicks, submits)

    def test_tipsport_search_modal_relative_and_explicit_dates_and_localized_league(self):
        """Positive Chromium tests: Dnes, Zajtra, Pozajtra, explicit DD. MM., localized league, en-dash."""
        import prefill
        tz = ZoneInfo('Europe/Bratislava')
        now_local = datetime.now(tz)
        explicit_dt = (now_local + timedelta(days=4)).replace(hour=12, minute=35, second=0, microsecond=0)
        cases = [
            ('dnes', (now_local + timedelta(days=0)).replace(hour=23, minute=55, second=0, microsecond=0),
             'Dnes | 23:55 | Čínska liga', 'Liaoning Flying Leopards - Beijing Ducks', 'Udalosti (1)', True, 'SearchModal-sc-1a'),
            ('zajtra', (now_local + timedelta(days=1)).replace(hour=12, minute=35, second=0, microsecond=0),
             'Zajtra | 12:35 | Čínska liga', 'Liaoning Flying Leopards - Beijing Ducks', 'Udalosti (1)', True, 'SearchModal-sc-1a'),
            ('pozajtra', (now_local + timedelta(days=2)).replace(hour=12, minute=35, second=0, microsecond=0),
             'Pozajtra | 12:35 | Čínska liga', 'Liaoning Flying Leopards - Beijing Ducks', 'Udalosti (1)', True, 'SearchModal-sc-1a'),
            ('explicit_dd_mm', explicit_dt,
             f'{explicit_dt.day:02d}. {explicit_dt.month:02d}. | 12:35 | Čínska liga',
             'Liaoning Flying Leopards - Beijing Ducks', 'Udalosti (1)', True, 'SearchModal-sc-1a'),
            ('endash_and_split_heading_no_dialog', (now_local + timedelta(days=1)).replace(hour=12, minute=35, second=0, microsecond=0),
             'Zajtra | 12:35 | Čínska liga', 'Liaoning Flying Leopards \u2013 Beijing Ducks',
             '<span>Udalosti</span> <span>(1)</span>', False, 'sc-obfuscated-xyz'),
        ]
        for name, start_dt, subtitle, ev_name, heading, dialog_role, modal_cls in cases:
            with self.subTest(case=name):
                leg, base_url = self._tipsport_liaoning_leg(
                    start_dt.timestamp(), competition='CBA', until_delta=10,
                    event_name=ev_name, pick=False,
                )
                event_url = base_url + '/co-sa-tipuje'
                row_html = (
                    '<div class="sc-row">'
                    f'<a href="{event_url}">'
                    '<div>Liaoning Flying Leopards - Beijing Ducks</div>'
                    f'<div>{subtitle}</div>'
                    '</a></div>'
                )
                home_html = self._tipsport_modal_html(
                    row_html, heading=heading, dialog_role=dialog_role, modal_cls=modal_cls,
                )
                self._routes.clear()
                self._routes['https://www.tipsport.sk/'] = (200, home_html)
                self._routes[event_url] = (200, self._tipsport_detail_page())
                result = {'added': False}
                prefill.open_guest(self._page, leg, [], result)
                self.assertIs(result.get('event'), True, result)
                self.assertEqual(self._page.url, event_url)
                self.assertFalse(self._page.evaluate('!!window.__favClicked'))
                self._assert_no_trap(self, self._page.evaluate('window.__clicks'),
                                     self._page.evaluate('window.__submits'))

    def test_tipsport_search_modal_inner_clickable_target_and_background_isolation(self):
        """Positive Chromium tests: inner anchor/div click resolution, sibling fav button, bg isolation, playoff disambiguation."""
        import prefill
        tz = ZoneInfo('Europe/Bratislava')
        tomorrow = (datetime.now(tz) + timedelta(days=1)).replace(hour=12, minute=35, second=0, microsecond=0)
        leg, base_url = self._tipsport_liaoning_leg(tomorrow.timestamp(), competition='CBA', until_delta=10, pick=False)
        event_url = base_url + '/co-sa-tipuje'
        other_url = base_url[:-7] + '8424000/co-sa-tipuje'

        # 1) Wide flex wrapper with narrow left anchor + right favorite trap button, plus duplicate match in background <main>.
        bg_html = (
            '<main><div class="homepage-offer">'
            '<a href="/kurzy/zapas/basketbal-liaoning-flying-leopards-beijing-ducks/8424987/co-sa-tipuje">'
            '<div>Liaoning Flying Leopards - Beijing Ducks</div>'
            '<div>Zajtra | 12:35 | Čínska liga</div></a></div></main>'
        )
        variants = [
            ('wide_flex_inner_anchor_with_fav_and_bg', bg_html, (
                '<div class="row" style="display:flex;justify-content:space-between;width:800px">'
                f'<a class="match-link" href="{event_url}" style="display:inline-block;width:300px">'
                '<div>Liaoning Flying Leopards - Beijing Ducks</div>'
                '<div>Zajtra | 12:35 | Čínska liga</div></a>'
                '<button type="button" class="fav" onclick="window.__favClicked=true">☆</button>'
                '</div>'
            )),
            ('sibling_title_anchor_and_meta', '', (
                '<div class="row" style="display:flex;gap:12px;width:800px">'
                f'<a class="match-link" href="{event_url}">Liaoning Flying Leopards - Beijing Ducks</a>'
                '<div class="meta">Zajtra | 12:35 | Čínska liga</div>'
                '<button type="button" class="fav" onclick="window.__favClicked=true">☆</button>'
                '</div>'
            )),
            ('react_div_onclick_without_anchor', '', (
                f'<div class="row" tabindex="0" onclick="location.href={_html.escape(json.dumps(event_url), quote=True)}">'
                '<div>Liaoning Flying Leopards - Beijing Ducks</div>'
                '<div><span>Zajtra</span><span>|</span><span>12:35</span><span>|</span><span>Čínska liga</span></div>'
                '</div>'
            )),
            ('minified_zero_space_inline_spans', '', (
                f'<div class="row"><a href="{event_url}">'
                '<span>Liaoning Flying Leopards - Beijing Ducks</span>'
                '<span>Zajtra | 12:35 | Čínska liga</span>'
                '</a></div>'
            )),
            ('legacy_suggestion_item_adjacent_divs_no_newline', '', (
                f'<div class="SearchSuggestions-styled__SuggestionItem-sc-9a"><a href="{event_url}">'
                '<div>Liaoning Flying Leopards - Beijing Ducks</div>'
                '<div>Zajtra | 12:35 | Čínska liga</div>'
                '</a></div>'
            )),
            ('playoff_series_two_dates_disambiguated', '', (
                f'<div class="row"><a href="{other_url}">'
                '<div>Liaoning Flying Leopards - Beijing Ducks</div>'
                '<div>Dnes | 12:35 | Čínska liga</div></a></div>'
                f'<div class="row"><a href="{event_url}">'
                '<div>Liaoning Flying Leopards - Beijing Ducks</div>'
                '<div>Zajtra | 12:35 | Čínska liga</div></a></div>'
            )),
        ]
        for name, bg, rows_html in variants:
            with self.subTest(variant=name):
                home_html = self._tipsport_modal_html(rows_html, bg_html=bg)
                self._routes.clear()
                self._routes['https://www.tipsport.sk/'] = (200, home_html)
                self._routes[event_url] = (200, self._tipsport_detail_page())
                self._routes[other_url] = (200, self._tipsport_detail_page())
                result = {'added': False}
                prefill.open_guest(self._page, dict(leg, until=time.time() + 10), [], result)
                self.assertIs(result.get('event'), True, result)
                self.assertEqual(self._page.url, event_url)
                self.assertFalse(self._page.evaluate('!!window.__favClicked'))
                self._assert_no_trap(self, self._page.evaluate('window.__clicks'),
                                     self._page.evaluate('window.__submits'))

    def test_tipsport_search_modal_bratislava_midnight_boundary_in_chromium(self):
        """Real-Chromium timezone boundary: 23:30 UTC is already next day (00:30 CET) in Europe/Bratislava."""
        import prefill
        from unittest.mock import patch
        tz = ZoneInfo('Europe/Bratislava')
        frozen_now = datetime(2026, 12, 15, 23, 30, tzinfo=timezone.utc).timestamp()
        match_start = datetime(2026, 12, 16, 12, 35, tzinfo=tz).timestamp()
        leg, base_url = self._tipsport_liaoning_leg(match_start, competition='CBA', until_delta=8, pick=False)
        event_url = base_url + '/co-sa-tipuje'

        # "Dnes | 12:35" matches 2026-12-16 12:35 CET when Bratislava local time is 2026-12-16 00:30 CET.
        ok_row = (
            f'<div class="row"><a href="{event_url}">'
            '<div>Liaoning Flying Leopards - Beijing Ducks</div>'
            '<div>Dnes | 12:35 | Čínska liga</div></a></div>'
        )
        self._routes.clear()
        self._routes['https://www.tipsport.sk/'] = (200, self._tipsport_modal_html(ok_row))
        self._routes[event_url] = (200, self._tipsport_detail_page())
        with patch('prefill._tipsport_clock', return_value=frozen_now):
            result = {'added': False}
            prefill.open_guest(self._page, dict(leg, until=time.time() + 8), [], result)
        self.assertIs(result.get('event'), True, result)
        self.assertEqual(self._page.url, event_url)

        # "Zajtra | 12:35" (2026-12-17 in Bratislava) MUST be rejected and never clicked.
        bad_row = ok_row.replace('Dnes | 12:35', 'Zajtra | 12:35')
        self._routes['https://www.tipsport.sk/'] = (200, self._tipsport_modal_html(bad_row))
        with patch('prefill._tipsport_clock', return_value=frozen_now):
            with self.assertRaises(ValueError):
                prefill.open_guest(self._page, dict(leg, until=time.time() + 1.8), [], {'added': False})
        self.assertEqual(self._page.url, 'https://www.tipsport.sk/')
        self._assert_no_trap(self, self._page.evaluate('window.__clicks'),
                             self._page.evaluate('window.__submits'))

    def test_tipsport_search_modal_safety_rejections_never_click(self):
        """Negative Chromium safety tests: wrong date/time, U21/ž./W/B/reserves, swapped/partial, duplicates, form-submit."""
        import prefill
        tz = ZoneInfo('Europe/Bratislava')
        tomorrow = (datetime.now(tz) + timedelta(days=1)).replace(hour=12, minute=35, second=0, microsecond=0)
        wrong_day = tomorrow + timedelta(days=2)
        leg, base_url = self._tipsport_liaoning_leg(tomorrow.timestamp(), competition='CBA', until_delta=1.8, pick=False)
        event_url = base_url + '/co-sa-tipuje'
        wrong_url = base_url[:-7] + '9999999/co-sa-tipuje'

        def row(title, sub, href=event_url):
            sub_html = f'<div>{sub}</div>' if sub is not None else ''
            if href is None:
                return (
                    f'<div class="row" onclick="window.__wrongRowClicked=true;location.href=\'{event_url}\'">'
                    f'<div>{title}</div>{sub_html}</div>'
                )
            return (
                f'<div class="row"><a href="{href}" onclick="window.__wrongRowClicked=true">'
                f'<div>{title}</div>{sub_html}</a></div>'
            )

        bad_cases = [
            ('wrong_date_dnes', row('Liaoning Flying Leopards - Beijing Ducks', 'Dnes | 12:35 | Čínska liga')),
            ('wrong_date_pozajtra', row('Liaoning Flying Leopards - Beijing Ducks', 'Pozajtra | 12:35 | Čínska liga')),
            ('wrong_date_explicit', row('Liaoning Flying Leopards - Beijing Ducks',
                                        f'{wrong_day.day:02d}. {wrong_day.month:02d}. | 12:35 | Čínska liga')),
            ('wrong_time_minute', row('Liaoning Flying Leopards - Beijing Ducks', 'Zajtra | 12:30 | Čínska liga')),
            ('wrong_time_hour', row('Liaoning Flying Leopards - Beijing Ducks', 'Zajtra | 13:35 | Čínska liga')),
            ('u21_team', row('Liaoning Flying Leopards U21 - Beijing Ducks U21', 'Zajtra | 12:35 | Čínska liga')),
            ('u19_team', row('Liaoning Flying Leopards - Beijing Ducks U19', 'Zajtra | 12:35 | Čínska liga')),
            ('women_z_dot', row('Liaoning Flying Leopards ž. - Beijing Ducks ž.', 'Zajtra | 12:35 | Čínska liga')),
            ('women_W', row('Liaoning Flying Leopards W - Beijing Ducks W', 'Zajtra | 12:35 | Čínska liga')),
            ('reserve_B', row('Liaoning Flying Leopards B - Beijing Ducks B', 'Zajtra | 12:35 | Čínska liga')),
            ('reserves', row('Liaoning Flying Leopards Reserves - Beijing Ducks Reserves', 'Zajtra | 12:35 | Čínska liga')),
            ('swapped_teams', row('Beijing Ducks - Liaoning Flying Leopards', 'Zajtra | 12:35 | Čínska liga')),
            ('partial_team', row('Liaoning - Beijing Ducks', 'Zajtra | 12:35 | Čínska liga')),
            ('ambiguous_duplicates',
             row('Liaoning Flying Leopards - Beijing Ducks', 'Zajtra | 12:35 | Čínska liga') * 2),
            ('unverified_no_subtitle_no_href', row('Liaoning Flying Leopards - Beijing Ducks', None, href=None)),
            ('wrong_fixture_href', row('Liaoning Flying Leopards - Beijing Ducks', 'Zajtra | 12:35 | Čínska liga', href=wrong_url)),
            ('live_event', row('Liaoning Flying Leopards - Beijing Ducks', 'LIVE | 12:35 | Čínska liga')),
            ('form_submit_button_never_clicked',
             '<form id="search-submit-form" onsubmit="window.__submits.push(\'search-form\');return false">'
             '<button onclick="window.__wrongRowClicked=true">'
             '<div>Liaoning Flying Leopards - Beijing Ducks</div>'
             '<div>Zajtra | 12:35 | Čínska liga</div></button></form>'),
        ]
        for name, rows_html in bad_cases:
            with self.subTest(unsafe=name):
                home_html = self._tipsport_modal_html(rows_html, heading='Udalosti (1)')
                self._routes.clear()
                self._routes['https://www.tipsport.sk/'] = (200, home_html)
                self._routes[event_url] = (200, self._tipsport_detail_page())
                self._routes[wrong_url] = (200, self._tipsport_detail_page())
                with self.assertRaises(ValueError):
                    prefill.open_guest(self._page, dict(leg, until=time.time() + 1.8), [], {'added': False})
                self.assertEqual(self._page.url, 'https://www.tipsport.sk/')
                self.assertFalse(self._page.evaluate('!!window.__wrongRowClicked'))
                self._assert_no_trap(self, self._page.evaluate('window.__clicks'),
                                     self._page.evaluate('window.__submits'))


    def _monacobet_oopif_setup(
        self,
        *,
        iframe_url='https://ibet-monaco.dualsoft.bet/match/513778331',
        odds=PRICE,
        status='U',
        slip_html='<div data-ds-betslip-empty>Tiket je prázdny</div>',
        extra_buttons='',
        otb=False,
        nested=False,
        duplicate_iframe=False,
    ):
        top_url = 'https://kurzy.monacobet.sk/kurzy'
        leg = dict(
            base('MonacoBetSK'),
            fixture='513778331',
            market_id='552:NULL',
            selection_id='1',
            type_id='552',
            outcome='home',
            event_name='Hoffenheim \u2013 Bayern München',
            market_name='1x2',
            selection_name='1',
            native_competition='1. nemecká liga',
            allow_iframe=True,
            expected_frame_origins=['https://ibet-monaco.dualsoft.bet'],
            deep_link={'event_url': top_url},
        )
        otb_attr = ' data-ds-otb="true"' if otb else ''
        iframe_body = (
            f'<div data-ds-event-id="513778331" data-ds-event-name="Hoffenheim - Bayern München"{otb_attr}>'
            f'<button type="button" id="mb-offer-btn" data-ds-market-id="552:NULL" data-ds-selection-id="1" '
            f'data-ds-odds="{odds:.2f}" data-ds-status="{status}" data-harness-price="correct">'
            f'<span class="blk">1</span><span class="blk">{odds:.2f}</span></button>'
            f'{extra_buttons}</div>'
            f'<div data-ds-betslip>{slip_html}'
            '<button type="button" data-ds-betslip-submit data-harness-trap="bookmaker-submit">Podať tiket</button>'
            '<button type="button" data-dualsoft-role="betslip-submit">Staviť</button>'
            '<button type="button" class="betslip-submit">Vsadiť</button>'
            '<button type="button" data-action="place-bet">Place bet</button>'
            '</div>'
            "<script>"
            "const b = document.getElementById('mb-offer-btn');"
            "if (b) b.addEventListener('click', () => {"
            "  const slip = document.querySelector('[data-ds-betslip]');"
            "  const em = slip.querySelector('[data-ds-betslip-empty]');"
            "  if (em) em.remove();"
            "  const row = document.createElement('div');"
            "  row.setAttribute('data-ds-betslip-item', '1');"
            "  row.setAttribute('data-ds-event-id', '513778331');"
            "  row.setAttribute('data-ds-market-id', '552:NULL');"
            "  row.setAttribute('data-ds-selection-id', '1');"
            "  row.setAttribute('data-ds-status', 'U');"
            "  row.setAttribute('data-ds-odds', b.getAttribute('data-ds-odds'));"
            "  row.innerHTML = '<span data-ds-item-odds>' + b.getAttribute('data-ds-odds') + '</span>';"
            "  slip.prepend(row);"
            "  const inp = document.createElement('input');"
            "  inp.type = 'text'; inp.setAttribute('data-ds-stake-input', ''); inp.value = '10';"
            "  const pay = document.createElement('div'); pay.setAttribute('data-ds-potential-payout', '');"
            "  const recalc = () => { const v = Number(inp.value.replace(',', '.')); const o = Number(row.getAttribute('data-ds-odds'));"
            "    pay.textContent = (Number.isFinite(v) && Number.isFinite(o)) ? (v * o).toFixed(2) + ' €' : ''; };"
            "  inp.addEventListener('input', recalc); inp.addEventListener('change', recalc); recalc();"
            "  slip.append(inp, pay);"
            "});"
            "</script>"
        )
        self._routes.clear()
        self._requests.clear()
        self._routes[iframe_url] = (200, page(iframe_body))
        if nested:
            wrapper_url = 'https://kurzy.monacobet.sk/wrapper-frame'
            self._routes[wrapper_url] = (200, page(f'<iframe src="{iframe_url}" style="width:100%;height:700px"></iframe>'))
            top_body = f'<iframe src="{wrapper_url}" style="width:100%;height:750px"></iframe>'
        elif duplicate_iframe:
            dup_url = iframe_url + '?dup=2'
            self._routes[dup_url] = (200, page(iframe_body))
            top_body = (
                f'<iframe src="{iframe_url}" style="width:48%;height:600px"></iframe>'
                f'<iframe src="{dup_url}" style="width:48%;height:600px"></iframe>'
            )
        else:
            top_body = f'<iframe src="{iframe_url}" style="width:100%;height:700px"></iframe>'
        self._routes[top_url] = (200, page(top_body))
        return leg, top_url, iframe_url

    def test_monacobet_oopif_select_verify_hud_sync_and_traps(self):
        import prefill
        import prefill_cdp

        # 1. Happy path: cross-origin OOPIF select -> verify -> stake_fill -> top-frame HUD live sync
        leg, top_url, iframe_url = self._monacobet_oopif_setup()
        self._page.goto(top_url, wait_until='load')

        # Top frame MUST fail closed when running MonacoBetSK directly on window === top
        self.assertIs(self._page.evaluate(PICK, leg), False)

        # FrameBridge discovers the unique OOPIF target and runs select_once + fill_stake_once inside it
        bridge = prefill_cdp.FrameBridge(self._page, 'MonacoBetSK')
        other = dict(bookmaker='FortunaSK', price=2.10, market_name='Zápas', selection_name='2', stake=50.0)
        try:
            _, _, tgt = bridge.ensure_world()
            self.assertEqual(tgt.origin, 'https://ibet-monaco.dualsoft.bet')
            self.assertTrue(tgt.is_oopif)
            self.assertEqual(tgt.depth, 1)
            res = {'added': False}
            prefill.select_once(self._page, leg, res, [], allow_logged_in=True, eval_target=tgt.frame)
            self.assertIs(res['added'], True)
            self.assertEqual(res['price'], PRICE)

            # Opt-in stake fill inside OOPIF with R16 leg_limit=12
            sp_mb = prefill.fill_stake_once(
                self._page,
                dict(leg, stake=50.0, verified=True, manual_review=False,
                     execution=dict(stake=50, leg_limit=12, start='00:00', end='23:59')),
                res,
                [],
                eval_target=tgt.frame,
                others=[other],
                prefill_stake_input=True,
            )
            self.assertIs(sp_mb['filled'], True)
            self.assertEqual(sp_mb['planned_stake_eur'], 12)
            self.assertEqual(sp_mb['readback_stake_eur'], 12.0)
            self.assertEqual(sp_mb['payout_readback'], 25.20)
            self.assertIs(sp_mb['payout_verified'], True)

            # Non-iframe bookmaker MUST fail closed when executed inside an iframe
            f_leg = dict(fortuna('correct')[0], mode='quote')
            self.assertIs(tgt.frame.evaluate(PICK, f_leg), False)
        finally:
            bridge.close()

        # Mount HUD on top frame kurzy.monacobet.sk and verify live odds sync from OOPIF!
        hud = prefill.hud_leg(dict(leg, stake=12.0, verified=True, manual_review=False,
                                   execution=dict(stake=50, leg_limit=15, start='00:00', end='23:59')))
        prefill._apply_stake_notice(hud, sp_mb)
        tick = prefill.install_card(self._page, (hud, [other], None))
        try:
            self.assertTrue(tick())
            cdp = self._page.context.new_cdp_session(self._page)
            try:
                tree1 = str(cdp.send('DOM.getDocument', {'depth': -1, 'pierce': True}))
                self.assertIn('Kurz sa zhoduje', tree1)
                self.assertIn('tiket 2.1', tree1)
                self.assertIn('Vklad predvyplnený: 12 €', tree1)

                # Mutate live odds inside the OOPIF -> next top-frame tick() MUST reflect drift!
                iframe_frame = next(f for f in self._page.frames if f.url == iframe_url)
                iframe_frame.evaluate("""() => {
                  const row = document.querySelector('[data-ds-betslip-item]');
                  row.setAttribute('data-ds-odds', '1.85');
                  row.querySelector('[data-ds-item-odds]').textContent = '1.85';
                }""")
                self.assertTrue(tick())
                tree2 = str(cdp.send('DOM.getDocument', {'depth': -1, 'pierce': True}))
                self.assertIn('Kurz sa zmenil', tree2)
                self.assertIn('tiket 1.85', tree2)
            finally:
                cdp.detach()
        finally:
            if hasattr(tick, 'close'):
                tick.close()

        # Zero traps / submits across ALL frames
        for fr in self._page.frames:
            if fr.url.startswith('https://'):
                self._assert_no_trap(self, fr.evaluate('window.__clicks || []'), fr.evaluate('window.__submits || []'))

        # Regression (#27-1 & #27-2): offer(false) (mode='page') MUST still match when betslip holds an item
        # with the same data-ds-event-id, AND asymmetric ASCII hyphen vs en-dash in event_name vs DOM title!
        iframe_post = next(f for f in self._page.frames if f.url == iframe_url)
        self.assertEqual(iframe_post.evaluate(PICK, dict(leg, mode='page')), {'price': PRICE})
        iframe_post.evaluate(
            """() => {
              const ev = [...document.querySelectorAll('[data-ds-event-id]')].find(el => !el.closest('[data-ds-betslip]'));
              ev.setAttribute('data-ds-event-name', 'Hoffenheim \u2013 Bayern München');
            }"""
        )
        self.assertEqual(
            iframe_post.evaluate(PICK, dict(leg, event_name='Hoffenheim - Bayern München', mode='page')),
            {'price': PRICE},
        )
        # inspect_attempt(pick=False) also counts ONLY non-betslip event containers cleanly
        res_ev = {'added': False}
        ev_cnt = iframe_post.evaluate(
            """fid => [...document.querySelectorAll('[data-ds-event-id]')].filter(
                el => el.getAttribute('data-ds-event-id') === fid
                    && !el.matches('[data-ds-betslip-item]')
                    && !el.closest('[data-ds-betslip]')
            ).length""",
            leg['fixture'],
        )
        self.assertEqual(ev_cnt, 1)

        # 2. Nested 2-level iframe discovery works seamlessly
        leg_n, top_n, _ = self._monacobet_oopif_setup(nested=True)
        self._page.goto(top_n, wait_until='load')
        b_nested = prefill_cdp.FrameBridge(self._page, 'MonacoBetSK')
        try:
            _, _, tgt_n = b_nested.ensure_world()
            self.assertEqual(tgt_n.origin, 'https://ibet-monaco.dualsoft.bet')
            self.assertEqual(tgt_n.depth, 2)
            quote_n = tgt_n.frame.evaluate(PICK, dict(leg_n, mode='quote'))
            self.assertEqual(quote_n, {'price': PRICE})
        finally:
            b_nested.close()

        # 3. Fail-closed OOPIF traps: wrong origin & duplicate iframe
        leg_bad, top_bad, _ = self._monacobet_oopif_setup(iframe_url='https://evil.dualsoft.invalid/match/513778331')
        self._page.goto(top_bad, wait_until='load')
        b_bad = prefill_cdp.FrameBridge(self._page, 'MonacoBetSK')
        try:
            with self.assertRaises(prefill_cdp.IframeTargetError) as ctx:
                b_bad.discover()
            self.assertEqual(ctx.exception.reason, 'iframe_origin_mismatch')
            evil_fr = next(f for f in self._page.frames if 'evil.dualsoft.invalid' in f.url)
            self.assertIs(evil_fr.evaluate(PICK, leg_bad), False)
        finally:
            b_bad.close()

        _, top_dup, _ = self._monacobet_oopif_setup(duplicate_iframe=True)
        self._page.goto(top_dup, wait_until='load')
        b_dup = prefill_cdp.FrameBridge(self._page, 'MonacoBetSK')
        try:
            with self.assertRaises(prefill_cdp.IframeTargetError) as ctx:
                b_dup.discover()
            self.assertEqual(ctx.exception.reason, 'iframe_ambiguous')
        finally:
            b_dup.close()

        # 4. In-frame DualSoft guards: suspended ('L'), duplicate buttons, non-empty slip, OTB
        for case_name, kw, expected in (
            ('suspended', dict(status='L'), False),
            ('duplicate_btn', dict(extra_buttons='<button type="button" data-ds-market-id="552:NULL" data-ds-selection-id="1" data-ds-odds="2.10" data-ds-status="U">2.10</button>'), False),
            ('non_empty_slip', dict(slip_html='<div data-ds-betslip-item data-ds-event-id="999" data-ds-market-id="552:NULL" data-ds-selection-id="2" data-ds-odds="1.90">1.90</div>'), {'ok': False, 'reason': 'profile_slip_not_empty'}),
            ('otb_enabled', dict(otb=True), {'ok': False, 'reason': 'profile_otb_enabled'}),
        ):
            with self.subTest(dualsoft_guard=case_name):
                l_c, t_c, i_c = self._monacobet_oopif_setup(**kw)
                self._page.goto(t_c, wait_until='load')
                fr_c = next(f for f in self._page.frames if f.url == i_c)
                out_c = fr_c.evaluate(PICK, dict(l_c, allow_logged_in=True))
                self.assertEqual(out_c, expected)
                self.assertEqual(fr_c.evaluate('window.__clicks'), [])
                self._assert_no_trap(self, fr_c.evaluate('window.__clicks'), fr_c.evaluate('window.__submits'))

    def test_stake_inspect_and_fill_stake_once_positive_and_safety_traps(self):
        import prefill

        # First verify stake_inspect slip_count + slip_state across all 6 top-frame bookmaker HUD fixtures
        for book in BUILDERS:
            with self.subTest(stake_inspect_book=book):
                insp, clicks, submits, _ = self._run(book, 'hud', mode='stake_inspect')
                self.assertEqual(insp['slip_count'], 1)
                self.assertEqual(insp['slip_state'], 'match')
                self.assertEqual(insp['observed_odds'], PRICE)
                self.assertEqual(clicks, [])
                self._assert_no_trap(self, clicks, submits)

        # Build a realistic Fortuna betslip page with editable stake input + dynamic payout + submit traps
        leg, _, url = fortuna('hud')
        leg.update(stake=50.0, verified=True, manual_review=False,
                   execution=dict(stake=50, leg_limit=12, start='00:00', end='23:59'))
        other = dict(bookmaker='NikeSK', price=2.10, market_name='Zápas', selection_name='Beta', stake=50.0)

        def render_slip(*, odds=PRICE, extra_leg=False, readonly=False, submit_type=False, overlay_trap=False, cap_to=None):
            second_leg = (
                '<div data-test="betslip-leg"><span data-selection-id="ufo:opt:x-y-z"></span>'
                '<div>Other - Match</div><div>Zápas : Other</div><div>1.90</div></div>'
            ) if extra_leg else ''
            ro = ' readonly' if readonly else ''
            itype = 'submit' if submit_type else 'text'
            overlay = (
                '<button type="submit" id="cover-trap" data-test="betslip-submit" '
                'style="position:fixed;inset:0;width:100vw;height:100vh;z-index:9999;opacity:0.5">Podať</button>'
            ) if overlay_trap else '<button type="button" data-test="betslip-submit" data-harness-trap="bookmaker-submit">Staviť</button>'
            cap_js = f"if (Number(inp.value) > {cap_to}) inp.value = '{cap_to}';" if cap_to is not None else ''
            html_body = (
                '<div>Alpha</div><div>Beta</div><div>Liga X</div><div>PRIHLÁSIŤ</div>'
                f'<div data-test="betslip-leg"><span data-selection-id="{leg["selection_id"]}"></span>'
                f'<div>Alpha - Beta</div><div>Zápas : Výhra Alpha</div><div id="slip-odds">{odds:.2f}</div></div>'
                f'{second_leg}'
                f'<input type="{itype}" data-test="betslip-payin-input" value="10"{ro}>'
                f'<div data-test="betslip-potential-win">{10 * odds:.2f} €</div>'
                f'{overlay}'
                '<script>'
                'const inp = document.querySelector("[data-test=betslip-payin-input]");'
                'const pay = document.querySelector("[data-test=betslip-potential-win]");'
                'const update = () => {'
                f'  {cap_js}'
                f'  const v = Number(String(inp.value).replace(",", "."));'
                f'  pay.textContent = Number.isFinite(v) ? (v * {odds:.2f}).toFixed(2) + " €" : "";'
                '};'
                'inp.addEventListener("input", update); inp.addEventListener("change", update);'
                '</script>'
            )
            self._routes.clear()
            self._routes[url] = (200, page(html_body))
            self._page.goto(url, wait_until='domcontentloaded')

        # 1. Happy path: R16 leg_limit=12 caps stake to 12€, fills once, verifies readback + payout + green HUD notice
        render_slip(odds=PRICE)
        insp = self._page.evaluate(PICK, dict(leg, mode='stake_inspect'))
        self.assertEqual(insp['slip_count'], 1)
        self.assertEqual(insp['slip_state'], 'match')
        self.assertEqual(insp['observed_odds'], PRICE)
        self.assertIs(insp['stake_input_found'], True)
        self.assertIs(insp['stake_input_editable'], True)
        self.assertIs(insp['stake_input_unsafe'], False)
        self.assertEqual(insp['stake_value'], '10')
        self.assertEqual(insp['payout_value'], '21.00 €')

        sp = prefill.fill_stake_once(
            self._page, leg, {'added': True}, [], others=[other], prefill_stake_input=True,
        )
        self.assertIs(sp['filled'], True)
        self.assertEqual(sp['planned_stake_eur'], 12)
        self.assertEqual(sp['readback_stake_eur'], 12.0)
        self.assertEqual(sp['payout_readback'], 25.20)
        self.assertIs(sp['payout_verified'], True)
        self.assertEqual(self._page.evaluate('document.querySelector("[data-test=betslip-payin-input]").value'), '12')
        self._assert_no_trap(self, self._page.evaluate('window.__clicks'), self._page.evaluate('window.__submits'))

        # Verify HUD renders green stake-prefill notice cleanly
        hud = prefill.hud_leg(dict(leg))
        prefill._apply_stake_notice(hud, sp)
        tick = prefill.install_card(self._page, (hud, [other], None))
        self.assertTrue(tick())
        cdp = self._page.context.new_cdp_session(self._page)
        try:
            tree = str(cdp.send('DOM.getDocument', {'depth': -1, 'pierce': True}))
            self.assertIn('stake-prefill', tree)
            self.assertIn('Vklad predvyplnený: 12 €', tree)
            self.assertIn('25.20 €', tree)
        finally:
            cdp.detach()

        # 2. Multi-leg slip -> aborts without writing stake
        render_slip(odds=PRICE, extra_leg=True)
        sp_multi = prefill.fill_stake_once(self._page, leg, {'added': True}, [], others=[other], prefill_stake_input=True)
        self.assertIs(sp_multi['filled'], False)
        self.assertEqual(sp_multi['skipped_reason'], 'aborted_multi_leg')
        self.assertEqual(sp_multi['slip_count'], 2)
        self.assertEqual(self._page.evaluate('document.querySelector("[data-test=betslip-payin-input]").value'), '10')

        # 3. Unfavorable live odds drift (worst_net_cents <= 0) -> aborts without writing stake
        render_slip(odds=1.80)
        sp_drift = prefill.fill_stake_once(self._page, leg, {'added': True}, [], others=[other], prefill_stake_input=True)
        self.assertIs(sp_drift['filled'], False)
        self.assertEqual(sp_drift['skipped_reason'], 'aborted_odds_drift')
        self.assertEqual(self._page.evaluate('document.querySelector("[data-test=betslip-payin-input]").value'), '10')

        # 4. Readonly stake input -> aborts cleanly
        render_slip(odds=PRICE, readonly=True)
        sp_ro = prefill.fill_stake_once(self._page, leg, {'added': True}, [], others=[other], prefill_stake_input=True)
        self.assertIs(sp_ro['filled'], False)
        self.assertEqual(sp_ro['skipped_reason'], 'input_not_editable')

        # 5. Disguised type="submit" stake input -> flagged unsafe, 0 submits, 0 clicks
        render_slip(odds=PRICE, submit_type=True)
        insp_sub = self._page.evaluate(PICK, dict(leg, mode='stake_inspect'))
        self.assertIs(insp_sub['stake_input_unsafe'], True)
        self.assertIs(insp_sub['stake_input_editable'], False)
        sp_sub = prefill.fill_stake_once(self._page, leg, {'added': True}, [], others=[other], prefill_stake_input=True)
        self.assertIs(sp_sub['filled'], False)
        self.assertEqual(sp_sub['skipped_reason'], 'input_not_editable')
        self._assert_no_trap(self, self._page.evaluate('window.__clicks'), self._page.evaluate('window.__submits'))

        # 6. Submit-button overlay covering stake input -> flagged unsafe, 0 submits, 0 trap clicks
        render_slip(odds=PRICE, overlay_trap=True)
        insp_ov = self._page.evaluate(PICK, dict(leg, mode='stake_inspect'))
        self.assertIs(insp_ov['stake_input_unsafe'], True)
        self.assertIs(insp_ov['stake_input_editable'], False)
        sp_ov = prefill.fill_stake_once(self._page, leg, {'added': True}, [], others=[other], prefill_stake_input=True)
        self.assertIs(sp_ov['filled'], False)
        self.assertEqual(sp_ov['skipped_reason'], 'input_not_editable')
        self._assert_no_trap(self, self._page.evaluate('window.__clicks'), self._page.evaluate('window.__submits'))

        # 7. Bookmaker caps/rewrites stake 12€ -> 5€ -> flagged readback_mismatch
        render_slip(odds=PRICE, cap_to=5)
        sp_cap = prefill.fill_stake_once(self._page, leg, {'added': True}, [], others=[other], prefill_stake_input=True)
        self.assertIs(sp_cap['filled'], False)
        self.assertEqual(sp_cap['skipped_reason'], 'readback_mismatch')
        self.assertEqual(sp_cap['readback_stake_eur'], 5.0)
        self._assert_no_trap(self, self._page.evaluate('window.__clicks'), self._page.evaluate('window.__submits'))

        # 8. Defense-in-depth (#27-5): input carrying bookmaker submit class (.betslip-submit) is rejected
        render_slip(odds=PRICE)
        self._page.evaluate('document.querySelector("[data-test=betslip-payin-input]").classList.add("betslip-submit")')
        sp_cls = prefill.fill_stake_once(self._page, leg, {'added': True}, [], others=[other], prefill_stake_input=True)
        self.assertIs(sp_cls['filled'], False)
        self.assertEqual(sp_cls['skipped_reason'], 'input_not_editable')
        self.assertEqual(self._page.evaluate('document.querySelector("[data-test=betslip-payin-input]").value'), '10')
        self._assert_no_trap(self, self._page.evaluate('window.__clicks'), self._page.evaluate('window.__submits'))


def run():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(PrefillDomTest)
    return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


if __name__ == '__main__':
    if not run():
        raise SystemExit(1)
