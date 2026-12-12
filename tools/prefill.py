"""Mac-only Classic companion. One temporary guest Chrome per confirmed request."""
import http.client
import json
import math
import os
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock

from playwright.sync_api import Error, sync_playwright

ORIGIN = 'http://127.0.0.1:18790'
HOST = '127.0.0.1:18791'
PICK = Path(__file__).with_suffix('.js').read_text(encoding='utf-8')
BUSY = Lock()
# Allow the other legs of the opportunity, but never stack windows for one bookmaker.
WINDOWS = {book: Lock() for book in ('FortunaSK', 'NikeSK', 'Tipos', 'Synottip')}
FIELDS = ('bookmaker', 'source', 'fixture', 'market_id', 'selection_id', 'outcome', 'price',
          'event_name', 'market_name', 'selection_name', 'native_start', 'native_competition')


def require(condition):
    if not condition:
        raise ValueError('unconfirmed')


def revalidate(key):
    conn = http.client.HTTPConnection('127.0.0.1', 18790, timeout=20)
    try:
        conn.request('POST', '/api/arb/revalidate', json.dumps({'key': key, 'force': True}),
                     {'Origin': ORIGIN, 'Content-Type': 'application/json'})
        response = conn.getresponse()
        require(response.status == 200)
        return json.load(response)
    finally:
        conn.close()


def checked_pick(request, result):
    """Never navigate to a caller-provided URL. Bind consent to the whole production episode."""
    state = result['state']
    key = request['key']
    proof = result['revalidation']
    require(result['ok'] is True and result['key'] == key and proof['status'] == 'confirmed')
    require(proof['force_fresh'] is True and proof['guarantee_verified'] is True
            and proof['quotes_fresh'] is True and proof['episode_since'] == request['episode'])
    require(state['running'] and state['eligibility']['ok'] and not state.get('error'))
    row, = [o for o in state['opportunities'] if o['key'] == key]
    require(row['state'] == 'active' and not row['live'] and row['actionable'] is True
            and row['identity_verified'] is True and not row.get('identity_provisional')
            and not row.get('pending_recheck') and row['settlement_status'] == 'compatible'
            and row['revalidation']['status'] == 'confirmed'
            and row['revalidation']['generation'] == proof['generation']
            and row['active_since'] == request['episode'] > 0)
    legs = row['legs']
    require([[leg.get(k) for k in FIELDS] for leg in legs] == request['legs'])
    allocation = row['allocation']
    require(allocation['valid'] and allocation['guarantee_safe'] and not allocation.get('preliminary'))
    def identities(items):
        return sorted(tuple(item[k] for k in ('bookmaker', 'fixture', 'market_id', 'selection_id', 'outcome', 'price'))
                      for item in items)
    require(identities(legs) == identities(allocation['legs']))
    index = request['index']
    require(type(index) is int and 0 <= index < len(legs))
    leg = legs[index]
    deadline = min(request['until'], row['identity_valid_until'], row['actionable_until'], leg['native_start'])
    require(math.isfinite(deadline) and deadline > max(time.time(), state.get('now', 0)))
    link = leg['deep_link']
    book, fid, mid, sid = (leg[k] for k in ('bookmaker', 'fixture', 'market_id', 'selection_id'))
    require((book, fid, mid, sid) == tuple(link[k] for k in ('bookmaker', 'native_event_id', 'native_market_id', 'native_selection_id')))
    require(leg['source'] in ('prematch', 'prematch-cdp') and leg['price'] > 1)
    if book in ('Tipos', 'Synottip'):
        host = 'tipkurz.etipos.sk' if book == 'Tipos' else 'sport.synottip.sk'
        require(all(re.fullmatch('[1-9][0-9]*', x) for x in (fid, mid, sid)))
        require(re.fullmatch(re.escape(f'https://{host}/zapas/{fid}') + 'cxx[0-9]+', link['event_url']))
        require(row['event']['sport'] == 'soccer' and leg['type_id'] == '19'
                and leg['market_name'] == 'Zápas' and leg['selection_name'] in ('1', 'X', '2'))
    else:
        require(book in ('FortunaSK', 'NikeSK') and link['capabilities']['prefill_betslip'] is True)
        if book == 'NikeSK':
            require(all(re.fullmatch('[1-9][0-9]{0,15}', x) and int(x) < 2**53 for x in (fid, mid, sid)))
            require(link['event_url'] == f'https://www.nike.sk/tipovanie/zapas/{fid}')
            require(link['betslip_url'] == f"{link['event_url']}?betId={mid}&selectionCode={sid}")
        else:
            option = re.fullmatch(r'ufo:opt:([a-z0-9]+-[a-z0-9]+)-([a-z0-9]+)-[a-z0-9]+', sid)
            require(option and fid == 'ufo:mtch:' + option[1] and mid == f'ufo:mkt:{option[1]}-{option[2]}')
            require(re.fullmatch(r'https://www\.ifortuna\.sk/stavkovanie/[a-z0-9/-]+\?filter=all&tab=offer', link['event_url']))
            require(link['betslip_url'] == link['event_url'] + '&productSelections=PREMATCH-' + sid.replace(':', '%3A'))
    return dict(leg, until=deadline)


def chrome_args(book):
    # Optional test-only CONNECT listener. Never pass upstream credentials to Chrome.
    port = os.getenv('TIPOS_TEST_CONNECT_PORT')
    if book != 'Tipos' or port is None:
        return []
    require(port.isascii() and port.isdecimal() and 0 < int(port) <= 65535)
    return [f'--proxy-server=http://127.0.0.1:{port}', '--proxy-bypass-list=<-loopback>',
            '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1', '--disable-quic',
            '--force-webrtc-ip-handling-policy=disable_non_proxied_udp']


def open_pick(page, leg):
    link = leg['deep_link']
    native = leg['bookmaker'] in ('Tipos', 'Synottip')
    url = link['event_url'] if native else link['betslip_url']
    denied = []
    page.on('response', lambda r: denied.append(r.status) if r.status in (401, 403, 407, 429) else None)
    require(time.time() < leg['until'])
    response = page.goto(url, wait_until='domcontentloaded', timeout=15000)
    require(response and response.status == 200 and not denied)
    if not native:
        require(time.time() < leg['until'] and page.url in (url, link['event_url']))
        return 'Odkaz otvorený v čistom Chrome. Obsah tiketu nie je overený. Skontroluj výber a kurz.'
    require(page.url == url and not response.request.redirected_from)
    page.locator('.event-detail-content .rate-btn.selectable').first.wait_for(timeout=8000)
    page.locator('.ticket-main-wrapper').get_by_text('Váš tiket neobsahuje žiadne tipy.', exact=True).wait_for(timeout=5000)
    require(not denied and page.evaluate(PICK, leg) == 'clicked')
    home, away = leg['event_name'].split(' - ')
    name = {'1': home, 'X': 'Remíza', '2': away}[leg['selection_name']]
    odds = f"{leg['price']:.2f}".replace('.', ',')
    page.wait_for_function('''expected => {
      const lines = document.querySelector('.ticket-main-wrapper')?.innerText.split('\\n') || [];
      return expected.every(text => lines.includes(text));
    }''', arg=['Počet tipov: 1', leg['event_name'], 'Zápas', 'Tip: ' + name, odds], timeout=5000)
    require(not denied and page.url == url)
    return f'Tiket obsahuje jeden tip: {name} · {odds}. Pred podaním ho skontroluj.'


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, message):
        body = json.dumps({'message': message}).encode()
        self.send_response(status)
        self.send_header('Access-Control-Allow-Origin', ORIGIN)
        self.send_header('Access-Control-Allow-Methods', 'POST')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        return self.path == '/prefill' and self.headers.get_all('Host') == [HOST] and self.headers.get_all('Origin') == [ORIGIN]

    def do_OPTIONS(self):
        self.reply(200 if self.allowed() else 403, '')

    def do_POST(self):
        if not self.allowed() or self.headers.get('Content-Type') != 'application/json':
            return self.reply(403, 'Nepovolený pôvod alebo formát.')
        if not BUSY.acquire(False):
            return self.reply(409, 'Práve sa overuje iný tiket.')
        locked = True
        window = None
        try:
            self.connection.settimeout(5)
            size = int(self.headers['Content-Length'])
            require(0 < size <= 16384)
            request = json.loads(self.rfile.read(size))
            require(isinstance(request['key'], str) and request['key'] and request['until'] > time.time())
            leg = checked_pick(request, revalidate(request['key']))
            slot = WINDOWS[leg['bookmaker']]
            if not slot.acquire(False):
                return self.reply(409, 'Najprv skontroluj a zatvor predchádzajúce okno tejto stávkovky.')
            window = slot
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel='chrome', headless=False, args=chrome_args(leg['bookmaker']))
                page = browser.new_page(viewport={'width': 1550, 'height': 940})
                try:
                    message = open_pick(page, leg)
                except (Error, ValueError):
                    self.reply(409, 'Výber nepotvrdený. Skontroluj samostatné okno. Pridanie sa nezopakuje.')
                else:
                    self.reply(200, message)
                locked = False
                BUSY.release()
                # Keep only this temporary context alive until the user closes it.
                while browser.is_connected() and page.context.pages:
                    page.context.pages[0].wait_for_timeout(1000)
        except (Error, OSError, http.client.HTTPException, KeyError, TypeError, ValueError):
            if locked:
                self.reply(409, 'Nepotvrdená príležitosť alebo nedostupný Chrome. Obnov zoznam.')
        finally:
            if window is not None:
                window.release()
            if locked:
                BUSY.release()


if __name__ == '__main__':
    ThreadingHTTPServer(('127.0.0.1', 18791), Handler).serve_forever()
