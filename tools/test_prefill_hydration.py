"""Offline DOM regressions for slow SPA hydration (FortunaSK + TipsportSK).

Realistic synthetic pages served only from memory (reject-all resolver,
every other request aborted): the Fortuna odds button / data-outcome and
the Tipsport search suggestion + event cells appear only after a delay,
modelling attempts that failed 1-2 times and succeeded on the 3rd.
No network, no submit control is ever clicked.
"""
import html as _html
import json
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from playwright.sync_api import sync_playwright

import prefill
from prefill import PICK, BrowserTimeout

PRICE = 2.10
START = (int(time.time()) // 60) * 60 + 86400
UNTIL = int(time.time()) + 600
EVENT = 'Alpha - Beta'
CSS = ('<style>body{font-family:sans-serif}.blk{display:block}'
       'button{display:block;padding:10px;margin:4px}</style>')
INIT = """
window.__clicks = []; window.__submits = [];
const describe = t => ({tag: t.tagName || '', id: t.id || '',
  price: ((t.closest && t.closest('[data-harness-price]')) || {}).dataset?.harnessPrice || '',
  trap: !!(t.closest && t.closest('[data-harness-trap]')),
  text: (((t.innerText || t.textContent) || '') + '').trim().slice(0, 60)});
document.addEventListener('click', e => {
  if (e.target.closest && e.target.closest('[data-harness-advance]')) {
    document.querySelector('[data-harness-search]').value = '';
    return;
  }
  window.__clicks.push(describe(e.target));
}, true);
document.addEventListener('submit', e => { e.preventDefault(); window.__submits.push(e.target.id || 'form'); }, true);
"""
TRAPS = ('<form id="trap-form" onsubmit="return false">'
         '<button type="submit" data-harness-trap="submit">PODAŤ</button></form>'
         '<button type="button" data-harness-trap="place">Place bet</button>')


def page(body):
    return ('<!doctype html><html><head><meta charset="utf-8"><title>synthetic</title>'
            + CSS + '</head><body>' + body + TRAPS + '</body></html>')


def fortuna_leg():
    sid = 'ufo:opt:abcd1234-ef56-mkt9-s1'
    url = 'https://www.ifortuna.sk/stavkovanie/futbal/alpha-beta?filter=all&tab=offer'
    leg = dict(bookmaker='FortunaSK', source='prematch', event_name=EVENT,
               market_name='Zápas', selection_name='Alpha', selection_long='Výhra Alpha',
               outcome='home', native_start=START, native_competition='Liga X',
               price=PRICE, mode='select', verify=False, until=UNTIL,
               fixture='ufo:mtch:abcd1234-ef56', market_id='ufo:mkt:abcd1234-ef56-mkt9',
               selection_id=sid, pick=True, deep_link={'event_url': url})
    return leg, url


def fortuna_button(shown=PRICE, sid='ufo:opt:abcd1234-ef56-mkt9-s1', name='Alpha',
                   long_name='Výhra Alpha', display='OPEN', market='ufo:mkt:abcd1234-ef56-mkt9'):
    outcome = json.dumps(dict(id=sid, marketId=market, name=name,
                              longName=long_name, displayType=display, odds=shown))
    return (f'document.querySelector("button.odds-button")?.remove();'
            f'document.body.insertAdjacentHTML("beforeend",\'<div><h2>Zápas</h2>\');'
            f'document.body.insertAdjacentHTML("beforeend",\'<button type="button" class="odds-button" data-id="{sid}" data-harness-price="correct" data-outcome=\\"{_html.escape(outcome, quote=True)}\\">'
            f'<span class="blk">{long_name}</span><span class="blk">{shown:.2f}</span></button></div>\');')



def fortuna_body(delay_ms=1200, button=None, overlay=False):
    btn = button if button is not None else fortuna_button()
    veil = '<div id="veil" style="position:fixed;inset:0;z-index:9;background:#0008">x</div>' if overlay else ''
    return ('<div>Alpha</div><div>Beta</div><div>Liga X</div><div>PRIHLÁSIŤ</div>'
            '<div>Tiket je prázdny</div>' + veil +
            '<div id="host"></div>'
            f'<script>setTimeout(()=>{{{btn}document.body.addEventListener("click",e=>{{'
            f'if(e.target.closest("button.odds-button")){{document.querySelectorAll("[data-test=betslip-leg]").forEach(x=>x.remove());const s=document.createElement("div");s.innerHTML="'
            f'<div data-test=\\"betslip-leg\\"><span data-selection-id=\\"ufo:opt:abcd1234-ef56-mkt9-s1\\"></span><div>Alpha - Beta</div><div>Zápas : Výhra Alpha</div><div>{PRICE:.2f}</div></div>";document.body.appendChild(s);'
            f'if(!document.querySelector("[data-test=betslip-payin-input]"))document.body.insertAdjacentHTML("beforeend","<input data-test=\\"betslip-payin-input\\">");}}}});'
            f'}},{delay_ms})</script>'
            '<button type="button" class="uc-deny-button" style="position:relative;z-index:10" onclick="document.getElementById(\'veil\')?.remove();this.remove()">odmietnuť</button>')


def tipsport_leg():
    base_url = 'https://www.tipsport.sk/kurzy/zapas/alpha-beta/8424987'
    leg = dict(bookmaker='TipsportSK', source='prematch', event_name=EVENT,
               market_name='Zápas', selection_name='1', type_id='WINNER_WHOLE_MATCH',
               label='Alpha', outcome='home', native_start=START,
               native_competition='Liga X', price=PRICE, mode='select', verify=False,
               until=UNTIL, fixture='8424987', market_id='111', selection_id='222',
               pick=True, deep_link={'event_url': base_url})
    return leg, base_url


def tipsport_home(delay_ms=1500, with_banners=True, suggestion='Alpha - Beta',
                  href=None, second_search_inserts=False):
    banners = ('<button type="button" onclick="this.remove()">Odmietnuť všetko</button>'
               '<button type="button" onclick="this.remove()">NEMÁM ZÁUJEM</button>') if with_banners else ''
    target = href or (tipsport_leg()[1] + '/co-sa-tipuje')
    item = f'<div class="SearchSuggestions-styled__SuggestionItem-x"><a href="{target}">{suggestion}</a></div>'
    refill = ("document.querySelector('[data-harness-search]').addEventListener('input',e=>{"
              "if(e.target.value==='Alpha - Beta')document.getElementById('suggest').innerHTML="
              + json.dumps(item.replace(suggestion, 'Alpha - Beta')) + ";});") if second_search_inserts else ''
    return page(
        '<div>Prihlásiť</div>' + banners +
        '<button type="button" onclick="document.querySelector(\'[data-harness-search]\').style.display=\'block\'">Hľadať</button>'
        '<input data-harness-search placeholder="Hľadať v ponuke" style="display:none">'
        '<div id="suggest"></div>'
        f'<script>{refill}setTimeout(()=>{{document.getElementById("suggest").innerHTML={json.dumps(item)};'
        f'}},{delay_ms})</script>')


def tipsport_event(delay_ms=1200, shown=PRICE):
    return page(
        '<div>Prihlásiť</div><div id="slip"></div><div id="host"></div>'
        f'<script>setTimeout(()=>{{document.getElementById("slip").textContent="Tiket je prázdny.";'
        f'document.getElementById("host").innerHTML='
        f'\'<div><div>Výsledok zápasu</div><div><div><div><div>'
        f'<button type="button" data-id="222" data-event-id="111" data-harness-price="correct" '
        f'data-atid="content||ODD||222||111||{shown:.2f}||8424987">'
        f'<span class="blk">Alpha</span><span class="blk">{shown:.2f}</span></button></div></div></div></div></div>\';'
        f'document.body.addEventListener("click",e=>{{'
        f'if(e.target.closest("button[data-id=\\"222\\"]")){{e.preventDefault();'
        f'document.getElementById("slip").innerHTML='
        f'\'<div data-atid="oppRow||222||111||{shown:.2f}||8424987"><div>Alpha - Beta</div>'
        f'<div>Výsledok zápasu: Alpha</div><div>{shown:.2f}</div></div><input data-atid="txtAmountPaid">\';'
        f'}}}});'
        f'}},{delay_ms})</script>')


def chromium_exe(pw):
    import shutil
    env = os.environ.get('CHROME_FOR_TESTING')
    candidates = [env, str(prefill.DEFAULT_CHROME), pw.chromium.executable_path,
                  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
                  shutil.which('google-chrome'), shutil.which('chromium'),
                  shutil.which('chromium-browser')]
    for c in candidates:
        if c and Path(c).is_file():
            return c
    raise RuntimeError('No Chromium found: install Playwright Chromium or set CHROME_FOR_TESTING')


class HydrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._pw = sync_playwright().start()
        try:
            cls._browser = cls._pw.chromium.launch(
                executable_path=chromium_exe(cls._pw), headless=True,
                args=['--no-first-run', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'])
            cls._context = cls._browser.new_context(viewport={'width': 1280, 'height': 900})
            cls._page = cls._context.new_page()
            cls._routes = {}
            def handler(route):
                url = route.request.url
                if url in cls._routes:
                    route.fulfill(status=200, content_type='text/html; charset=utf-8',
                                  body=cls._routes[url])
                else:
                    route.abort()
            cls._context.route('**/*', handler)
        except Exception:
            cls._pw.stop()
            raise

    def setUp(self):
        self._routes = type(self)._routes
        self._page = self._context.new_page()
        self._page.add_init_script(INIT)
        self.addCleanup(self._page.close)

    def _fresh_page(self):
        p = self._context.new_page()
        p.add_init_script(INIT)
        self.addCleanup(p.close)
        return p

    @classmethod
    def tearDownClass(cls):
        cls._browser.close()
        cls._pw.stop()

    def _no_trap(self, page=None):
        page = page or self._page
        clicks = page.evaluate('window.__clicks') or []
        self.assertEqual(page.evaluate('window.__submits') or [], [])
        self.assertEqual([c for c in clicks if c.get('trap')], [])

    def test_fortuna_late_hydration_selects_once_via_inspect_attempt(self):
        leg, url = fortuna_leg()
        self._routes.clear(); self._routes.update({url: page(fortuna_body())})
        p = self._page
        p.goto(url, wait_until='domcontentloaded')
        # Before hydration the exact PICK quote is not ready (attempts 1-2 shape).
        early = dict(leg, mode='quote', deep_link={'event_url': url})
        self.assertIs(p.evaluate(PICK, early), False)
        result = prefill.inspect_attempt(p, leg)
        self.assertIs(result['added'], True, result)
        self.assertEqual(result['price'], PRICE)
        clicks = p.evaluate('window.__clicks')
        self.assertEqual([c['price'] for c in clicks if c.get('price')], ['correct'])
        self._no_trap()

    def test_fortuna_wrong_outcome_after_hydration_never_clicks(self):
        leg, url = fortuna_leg()
        for label, btn in (
                ('name', fortuna_button(name='Beta')),
                ('longName', fortuna_button(long_name='Výhra Beta')),
                ('display', fortuna_button(display='SUSPENDED')),
                ('market', fortuna_button(market='ufo:mkt:abcd1234-ef56-other'))):
            with self.subTest(label=label):
                p = self._fresh_page()
                self._routes.clear(); self._routes.update({url: page(fortuna_body(button=btn))})
                p.goto(url, wait_until='domcontentloaded')
                result = prefill.inspect_attempt(p, dict(leg, until=int(time.time()) + 3))
                self.assertIsNot(result['added'], True, result)
                clicks = p.evaluate('window.__clicks')
                self.assertEqual([c for c in clicks if c.get('price')], [])
                self._no_trap(p)

    def test_fortuna_cookie_overlay_declined_then_clicks(self):
        leg, url = fortuna_leg()
        self._routes.clear(); self._routes.update({url: page(fortuna_body(delay_ms=300, overlay=True))})
        p = self._page
        p.goto(url, wait_until='domcontentloaded')
        result = prefill.inspect_attempt(p, leg)
        self.assertIs(result['added'], True, result)
        self._no_trap()

    def test_tipsport_delayed_suggestion_and_event_hydration(self):
        leg, base_url = tipsport_leg()
        home_url = 'https://www.tipsport.sk/'
        event_url = base_url + '/co-sa-tipuje'
        self._routes.clear(); self._routes.update({home_url: tipsport_home(), event_url: tipsport_event()})
        p = self._page
        result = {'added': False}
        prefill.open_guest(p, leg, [], result)
        self.assertIs(result['added'], True, result)
        self.assertEqual(result['price'], PRICE)
        clicks = p.evaluate('window.__clicks')
        self.assertEqual([c['price'] for c in clicks if c.get('price')], ['correct'])

    def test_tipsport_denied_before_click_never_navigates_to_price(self):
        leg, base_url = tipsport_leg()
        self._routes.clear(); self._routes.update({'https://www.tipsport.sk/': tipsport_home(delay_ms=100)})
        p = self._page
        result = {'added': False}
        with self.assertRaises(ValueError):
            prefill.open_guest(p, leg, ['403 · document · www.tipsport.sk'], result)
        self.assertEqual([c for c in (p.evaluate('window.__clicks') or []) if c.get('price')], [])

    def test_tipsport_missing_suggestion_fails_without_price_click(self):
        leg, base_url = tipsport_leg()
        self._routes.clear(); self._routes.update({'https://www.tipsport.sk/': tipsport_home(delay_ms=60_000)})
        p = self._page
        result = {'added': False}
        with self.assertRaises(Exception):
            prefill.open_guest(p, dict(leg, until=int(time.time()) + 30), [], result)
        price_clicks = [c for c in p.evaluate('window.__clicks') if c.get('price')]
        self.assertEqual(price_clicks, [])

    def test_tipsport_u21_prefix_suggestion_never_clicked(self):
        leg, base_url = tipsport_leg()
        home_url = 'https://www.tipsport.sk/'
        wrong = base_url[:-7] + '9999999/co-sa-tipuje'
        self._routes.clear(); self._routes.update({
            home_url: tipsport_home(delay_ms=200, suggestion='Alpha - Beta U21', href=wrong),
            wrong: tipsport_event(delay_ms=100)})
        p = self._page
        result = {'added': False}
        with self.assertRaises(Exception):
            prefill.open_guest(p, dict(leg, until=int(time.time()) + 20), [], result)
        clicks = p.evaluate('window.__clicks') or []
        self.assertEqual([c for c in clicks if c.get('price')], [])
        self.assertNotIn(wrong, p.url)

    def test_tipsport_home_highlight_across_breaks_still_clicks(self):
        leg, base_url = tipsport_leg()
        home_url = 'https://www.tipsport.sk/'
        event_url = base_url + '/co-sa-tipuje'
        html = tipsport_home(delay_ms=100, suggestion='<span>Alpha</span>\n<span> - </span>\n<span>Beta</span>')
        self._routes.clear(); self._routes.update({home_url: html, event_url: tipsport_event(delay_ms=100)})
        p = self._page
        result = {'added': False}
        prefill.open_guest(p, leg, [], result)
        self.assertIs(result['added'], True, result)

    def test_tipsport_refill_after_u21_then_exact_clicks_once(self):
        leg, base_url = tipsport_leg()
        home_url = 'https://www.tipsport.sk/'
        event_url = base_url + '/co-sa-tipuje'
        html = tipsport_home(delay_ms=100, suggestion='Alpha - Beta U21',
                             href=event_url, second_search_inserts=True)
        self._routes.clear(); self._routes.update({home_url: html, event_url: tipsport_event(delay_ms=100)})
        p = self._page
        result = {'added': False}
        prefill.open_guest(p, dict(leg, until=int(time.time()) + 25), [], result)
        self.assertIs(result['added'], True, result)
        clicks = p.evaluate('window.__clicks') or []
        self.assertEqual([c['price'] for c in clicks if c.get('price')], ['correct'])

    def test_fortuna_failed_hydration_does_not_report_event(self):
        leg, url = fortuna_leg()
        self._routes.clear(); self._routes.update({url: page(fortuna_body(delay_ms=60_000))})
        p = self._page
        result = prefill.inspect_attempt(p, dict(leg, until=int(time.time()) + 3))
        self.assertIsNot(result.get('event'), True, result)
        self.assertIs(result['added'], False, result)



def run():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(HydrationTest)
    return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


if __name__ == '__main__':
    if not run():
        raise SystemExit(1)
