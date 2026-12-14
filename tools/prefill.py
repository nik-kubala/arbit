"""Mac-only: isolated guest picks or observation in a dedicated local profile."""
import stat
import http.client
import json
import sys
import os
import re
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from playwright.sync_api import Error, TimeoutError as BrowserTimeout, sync_playwright
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from surebet.inspector.betproof import BetproofError, FIELDS, checked_row

ORIGIN = 'http://127.0.0.1:18790'
HOST = '127.0.0.1:18791'
PICK = Path(__file__).with_suffix('.js').read_text(encoding='utf-8')
HUD = Path(__file__).with_name('prefill_hud.js').read_text(encoding='utf-8')
BUSY = Lock()
# Allow the other legs of the opportunity, but never stack windows for one bookmaker.
GUEST = ('Stake', 'TipsportSK')
MATCH_SPORTS = {'soccer': 'Futbal', 'basketball': 'Basketbal', 'handball': 'Hádzaná', 'icehockey': 'Hokej'}
HOME = {'FortunaSK': 'https://www.ifortuna.sk/', 'NikeSK': 'https://www.nike.sk/tipovanie',
        'Tipos': 'https://tipkurz.etipos.sk/', 'Synottip': 'https://sport.synottip.sk/',
        'Stake': 'https://stake.com/', 'TipsportSK': 'https://www.tipsport.sk/'}
WINDOWS = {book: Lock() for book in HOME}
PREVIEW = Lock()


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


def inspector_get(path, **params):
    conn = http.client.HTTPConnection('127.0.0.1', 18790, timeout=12)
    try:
        conn.request('GET', path + '?' + urlencode(params))
        response = conn.getresponse()
        return json.load(response) if response.status == 200 else {}
    finally:
        conn.close()


def attempt_leg(request):
    """Unverified reference. Only Inspector may supply a destination; never use an import URL."""
    snapshot = request['leg']
    book = snapshot['bookmaker']
    fallback = dict(bookmaker=book, pick=False, deep_link={'event_url': HOME[book]})
    require(request.get('archive') is None)
    if request['live'] is not False:
        return fallback
    ids = {k: snapshot.get(k) or '' for k in FIELDS[:5]}
    if not ids['fixture'] or ids['source'] not in ('prematch', 'prematch-cdp'):
        return fallback
    current = inspector_get('/api/arb/leg', **ids)
    url = current.get('event_url')
    if not url or urlsplit(url).netloc != urlsplit(HOME[book]).netloc or urlsplit(url).scheme != 'https':
        return fallback
    mismatch = any(snapshot.get(k) and snapshot[k] != current.get(k)
                   for k in ('event_name', 'native_start', 'native_competition'))
    # Stake reuses 12/13 across totals. The snapshot must also identify the original line.
    needs_line = book == 'Stake' and current.get('type_id') in ('412', '314')
    pick = (not mismatch and request['pick'] is True and all(ids.values()) and (current.get('price') or 0) > 1
            and (current.get('native_start') or 0) > time.time()
            and (not needs_line or bool(snapshot.get('selection_name')))
            and all(not snapshot.get(k) or snapshot[k] == current.get(k)
                    for k in ('market_name', 'type_id', 'selection_name')))
    return dict(current, **ids, pick=pick, mismatch=mismatch, deep_link={'event_url': url}, until=time.time()+45)


def guest_target(leg):
    fid, mid, sid = (leg[k] for k in ('fixture', 'market_id', 'selection_id'))
    url = leg['deep_link']['event_url']
    home, away = leg['event_name'].split(' - ')
    kind, name = leg['type_id'], leg['selection_name']
    require(home and away and home != away and name)
    if leg['bookmaker'] == 'TipsportSK':
        require(all(re.fullmatch('[1-9][0-9]*', x) for x in (fid, mid, sid)))
        require(re.fullmatch(r'https://www\.tipsport\.sk/kurzy/zapas/[a-z0-9-]+/' + fid, url))
        if kind == 'WINNER_WHOLE_MATCH':
            labels = {'1': home, '0': 'Remíza', '2': away, '10': 'Neprehra ' + home, '02': 'Neprehra ' + away}
            require(name in labels)
            return labels[name]
        # Other markets must show the exact native selection label beside the native IDs.
        return name
    require(leg['bookmaker'] == 'Stake' and re.fullmatch(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', fid))
    require(re.fullmatch(r'https://stake\.com/sports/(?:[a-z0-9_-]+/){3}'
                         + str(int(leg['native_start'] * 1000)) + r'-[a-z0-9_-]+', url))
    require(mid == f'{fid}:mkt{kind}')
    if kind in ('412', '314'):
        if kind == '314':
            require('/sports/volleyball/' in url)
        require(leg['market_name'] == ('Total Sets' if kind == '314' else 'Total (Incl. Overtime and Penalties)')
                and re.fullmatch(r'(Over|Under) [0-9]+(?:\.[0-9]+)?', name)
                and sid == ('12' if name.startswith('Over ') else '13'))
    else:
        yes_no = {'74': 'Yes', '76': 'No'}
        teams = {'4': home, '5': away}
        markets = {
            '406': ('Winner (Incl. Overtime and Penalties)', teams),
            '1': ('1x2', {'1': home, '2': 'Draw', '3': away}),
            '10': ('Double Chance', {'9': home+' or Draw', '10': home+' or '+away, '11': 'Draw or '+away}),
            '419': ('Odd/Even (Incl. Overtime and Penalties)', {'70': 'Odd', '72': 'Even'}),
            '29': ('Both Teams to Score', yes_no),
            '75': ('1st Half - Both Teams to Score', yes_no),
            '95': ('2nd Half - Both Teams to Score', yes_no),
        }
        require(kind in markets and leg['market_name'] == markets[kind][0] and markets[kind][1].get(sid) == name)
        if kind == '419':
            require('/sports/ice-hockey/' in url)
        elif kind not in ('1', '406'):
            require('/sports/soccer/' in url)
    return name


def checked_pick(request, result, *, with_card=False):
    """Never navigate to a caller-provided URL. Bind consent to the whole production episode."""
    try:
        checked = checked_row(request, result, time.time())
    except (BetproofError, KeyError, TypeError, ValueError) as exc:
        raise ValueError('unconfirmed') from exc
    row, legs = checked['row'], checked['row']['legs']
    index = request['index']
    require(type(index) is int and 0 <= index < len(legs))
    leg = legs[index]
    # checked_row deadline cez všetky nohy je tvrdejší než pôvodný per-leg termín.
    deadline = checked['deadline']
    link = leg['deep_link']
    book, fid, mid, sid = (leg[k] for k in ('bookmaker', 'fixture', 'market_id', 'selection_id'))
    require((book, fid, mid, sid) == tuple(link[k] for k in ('bookmaker', 'native_event_id', 'native_market_id', 'native_selection_id')))
    require(leg['source'] in ('prematch', 'prematch-cdp') and leg['price'] > 1)
    if book in GUEST:
        guest_target(leg)
    elif book in ('Tipos', 'Synottip'):
        host = 'tipkurz.etipos.sk' if book == 'Tipos' else 'sport.synottip.sk'
        require(all(re.fullmatch('[1-9][0-9]*', x) for x in (fid, mid, sid)))
        require(re.fullmatch(re.escape(f'https://{host}/zapas/{fid}') + 'cxx[0-9]+', link['event_url']))
        require(leg['type_id'] == '19' and leg['market_name'] == 'Zápas'
                and row['event']['sport'] in MATCH_SPORTS
                and leg['selection_name'] in ('1', 'X', '0', '2'))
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
    target = dict(leg, until=deadline, pick=True, verified=True, sport=row['event']['sport'])
    return (target, card_data(request, row, target)) if with_card else target


def card_data(request, row, leg):
    fields = ('bookmaker', 'fixture', 'market_id', 'selection_id', 'outcome', 'price')
    others = []
    url = leg['deep_link']['event_url']
    target = dict(leg, mode='hud', routes=[url])
    book = leg['bookmaker']
    if book in GUEST:
        target['label'] = guest_target(leg)
        suffix = '/co-sa-tipuje' if book == 'TipsportSK' else {
            '419': '/markets/all', '75': '/markets/1st2ndhalfmarkets', '95': '/markets/1st2ndhalfmarkets',
        }.get(leg['type_id'])
        if suffix:
            target['routes'].append(url + suffix)
    elif book == 'FortunaSK':
        target['selection_long'] = current_leg(leg).get('selection_long')
    elif book == 'Synottip' and leg['selection_name'] == '0' and leg.get('outcome') == 'draw':
        target['selection_name'] = 'X'
    for i, current in enumerate(row['legs']):
        item, = [a for a in row['allocation']['legs'] if all(a[k] == current[k] for k in fields)]
        stake = item['stake']
        require(type(stake) in (float, int) and 0 < stake < float('inf'))
        if i == request['index']:
            target['stake'] = stake
        else:
            others.append(dict(bookmaker=current['bookmaker'], price=current['price'],
                               market_name=current['market_name'], selection_name=current['selection_name'], stake=stake))
    require(others and 'stake' in target)
    data = dict(key=row['key'], inspector_since=request['episode'], index=request['index'],
                legs=[[l.get(k) for k in FIELDS] for l in row['legs']])
    return target, others, ORIGIN + '/operator/bettracker/#bt=' + quote(json.dumps(data), safe='')


def install_card(page, card):
    leg, others, url = card
    require(page.url in leg['routes'])
    cdp = page.context.new_cdp_session(page)
    frame = cdp.send('Page.getFrameTree')['frameTree']['frame']['id']
    world = cdp.send('Page.createIsolatedWorld', {'frameId': frame, 'worldName': 'manual-check'})
    expr = f'({HUD})({json.dumps(leg)}, {json.dumps(others)}, ({PICK}))'
    result = cdp.send('Runtime.evaluate', {'expression': expr, 'contextId': world['executionContextId']})
    require('exceptionDetails' not in result)
    poll = dict(objectId=result['result']['objectId'], functionDeclaration='function(){ return this(); }')

    def tick():
        try:
            state = cdp.send('Runtime.callFunctionOn', poll)['result'].get('value')
        except Error:
            return False  # navigation destroys the isolated world
        if state == 'record':
            subprocess.run(['/usr/bin/open', url], timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return state in ('watch', 'record')
    return tick


def chrome_args(book):
    # Optional test-only CONNECT listener. Never pass upstream credentials to Chrome.
    port = os.getenv('TIPOS_TEST_CONNECT_PORT')
    if book != 'Tipos' or port is None:
        return []
    require(port.isascii() and port.isdecimal() and 0 < int(port) <= 65535)
    return [f'--proxy-server=http://127.0.0.1:{port}', '--proxy-bypass-list=<-loopback>',
            '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1', '--disable-quic',
            '--force-webrtc-ip-handling-policy=disable_non_proxied_udp']


ROOT = Path.home() / '.config/surebet-private/prefill'
DEFAULT_CHROME = ROOT / '159.0.8154.59/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing'


def proxy_args(path, book):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return []
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_mode & 0o077 == 0)
    ports = json.loads(path.read_text())
    require(isinstance(ports, dict) and all(k in WINDOWS and type(v) is int and 0 < v <= 65535
                                            for k, v in ports.items()))
    if book not in ports:
        return []
    return [f'--proxy-server=http://127.0.0.1:{ports[book]}', '--proxy-bypass-list=<-loopback>',
            '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1', '--disable-quic',
            '--force-webrtc-ip-handling-policy=disable_non_proxied_udp']


@contextmanager
def private_page(pw, book):
    require(book in WINDOWS)
    profile = ROOT / book
    for folder in (ROOT.parent, ROOT, profile):
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        info = folder.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077)
    # Dedicated browser process; no TCP debugger on the owner's authenticated profile.
    args = [f'--user-data-dir={profile}', '--remote-debugging-pipe', '--no-first-run',
            '--no-default-browser-check', '--window-size=1280,920', *proxy_args(ROOT / 'proxy.json', book), 'about:blank']
    context = pw.chromium.launch_persistent_context(profile, executable_path='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', headless=False,
        no_viewport=True, ignore_default_args=True, args=args, timeout=12000)
    try:
        page, = context.pages
        require(page.url == 'about:blank')
        yield page
    finally:
        context.close()


def executable():
    exe = os.environ.get('CHROME_FOR_TESTING', str(DEFAULT_CHROME))
    require(Path(exe).is_absolute() and Path(exe).is_file())
    return exe


@contextmanager
def guest_page(pw, book):
    exe = executable()
    if book not in GUEST:
        browser = pw.chromium.launch(executable_path=exe, headless=False,
                                     args=['--window-size=1200,940', *chrome_args(book)])
        try:
            yield browser.new_page(no_viewport=True)
        finally:
            browser.close()
        return
    with tempfile.TemporaryDirectory(prefix='classic-guest-') as profile:
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        chrome = subprocess.Popen([exe, '--user-data-dir=' + profile, f'--remote-debugging-port={port}',
                                   '--remote-debugging-address=127.0.0.1',
                                   '--no-first-run', '--window-size=1200,940', 'about:blank'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            # Never attach to a pre-existing window, even if another process took the port.
            for _ in range(40):
                require(chrome.poll() is None)
                if subprocess.run(['/usr/sbin/lsof', '-anP', '-p', str(chrome.pid),
                                   f'-iTCP@127.0.0.1:{port}', '-sTCP:LISTEN'],
                                  stdout=subprocess.DEVNULL).returncode == 0:
                    break
                time.sleep(.1)
            else:
                raise ValueError('Chrome startup')
            browser = pw.chromium.connect_over_cdp(f'http://127.0.0.1:{port}', timeout=5000)
            context, = browser.contexts
            page, = context.pages
            require(page.url == 'about:blank')
            yield page
        finally:
            if chrome.poll() is None:
                chrome.terminate()
                try:
                    chrome.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    chrome.kill()
                    chrome.wait()


def open_guest(page, leg, denied, result):
    stake = leg['bookmaker'] == 'Stake'
    url = leg['deep_link']['event_url']
    home, away = leg['event_name'].split(' - ')
    page.set_default_timeout(6000)

    def ready():
        require(not denied and time.time() < leg['until'])

    def navigate(control):
        control.wait_for()
        ready()
        control.click()

    ready()
    root = 'https://stake.com/' if stake else 'https://www.tipsport.sk/'
    response = page.goto(root, wait_until='domcontentloaded', timeout=15000)
    require(response and response.status == 200 and not response.request.redirected_from and page.url == root)
    if stake:
        path = url[len(root)-1:]
        # Search includes competitions missing from the Top Sports sidebar.
        page.get_by_test_id('search').wait_for()
        ready()
        page.keyboard.press('Meta+k')
        navigate(page.get_by_text('Sportsbook', exact=True).first)
        ready()
        page.get_by_test_id('search').first.fill(home)
        links = page.locator(f'a[href="{path}"]')
        links.filter(has_text=re.compile('^' + re.escape(leg['event_name']) + '$')).wait_for()
        team = links.filter(has_text=re.compile('^(?:' + re.escape(home) + '|' + re.escape(away) + ')$'))
        navigate(team.first)
        page.wait_for_url(url)
        page.get_by_text(re.compile(': ' + re.escape(leg['event_name']) + r' \| Sports Betting$')).first.wait_for(state='attached')
        result['event'] = True
        if not leg['pick']:
            return
        if leg['type_id'] == '419':
            navigate(page.get_by_test_id('tab-all'))
            page.wait_for_url(url + '/markets/all')
        elif leg['type_id'] in ('75', '95'):
            navigate(page.get_by_test_id('tab-1st2ndhalfmarkets'))
            page.wait_for_url(url + '/markets/1st2ndhalfmarkets')
            header = page.get_by_text('Half - Both Teams to Score', exact=True)
            block = header.locator('xpath=ancestor::*[.//button[normalize-space(.)="2nd Half"]][1]')
            half = '1st Half' if leg['type_id'] == '75' else '2nd Half'
            period = block.get_by_role('button', name=half, exact=True)
            if period.get_attribute('aria-pressed') == 'false':
                navigate(period)
    else:
        navigate(page.get_by_text('Odmietnuť všetko', exact=True))
        navigate(page.get_by_text('NEMÁM ZÁUJEM', exact=True))
        navigate(page.get_by_text('Hľadať', exact=True))
        search = page.get_by_placeholder('Hľadať v ponuke', exact=True)
        ready()
        search.fill(home)
        choices = page.locator('[class*=SearchSuggestions-styled__SuggestionItem]').filter(
            has_text=leg['event_name'])
        page.locator('[class*=SearchSuggestions-styled__SuggestionItem]').first.wait_for()
        if not choices.count():
            ready()
            search.fill(leg['event_name'])
            navigate(choices.get_by_text(leg['event_name'], exact=True))
        else:
            navigate(choices.get_by_text(home, exact=True))
        page.wait_for_url(url + '/co-sa-tipuje')
        result['event'] = True
        if not leg['pick']:
            return
        page.get_by_text('Tiket je prázdny.', exact=True).wait_for()
        page.locator(f'[data-id="{leg["selection_id"]}"][data-event-id="{leg["market_id"]}"]').first.wait_for()
    ready()
    label = guest_target(leg)
    target = dict(leg, label=label, verify=False)
    select_once(page, target, result, denied)


def watch_access(page, leg):
    denied = []
    def observe(response):
        if response.headers.get('cf-mitigated') == 'challenge':
            denied.append('challenge')
            return
        if response.status not in (401, 403, 407, 429):
            return
        # A broken promotional image is not a ticket-builder response.
        if (leg['bookmaker'] == 'TipsportSK' and response.status == 403
                and response.request.resource_type == 'image'
                and response.url.startswith('https://www.tipsport.sk/imgproxy/')):
            return
        u = urlsplit(response.url)
        # The signed-out Fortuna page probes the account even with a usable public offer.
        if (leg['bookmaker'] == 'FortunaSK' and response.status == 401 and u.netloc == 'api.ifortuna.sk'
                and u.path in ('/v1/_validate-login-session', '/pams/api/v2/player/details')):
            return
        denied.append(f'{response.status} · {response.request.resource_type} · {u.hostname}')
    page.on('response', observe)
    return denied


def select_once(page, target, result, denied):
    # Read twice, click at most once. A price change after preview cancels the click.
    preview = dict(target, mode='quote')
    quote = page.wait_for_function(PICK, arg=preview, polling=200, timeout=10000).json_value()
    require(not denied and isinstance(quote, dict) and quote['price'] > 1)
    result.update(event=True, market=True, selection=True, price=quote['price'])
    if target.get('verified') and quote['price'] != target['price']:
        result['message'] = 'Kurz sa zmenil. Nič som nepridal.'
        return
    target = dict(target, price=quote['price'], mode='select')
    page.wait_for_function(PICK, arg=dict(target, mode='preview'), polling=150, timeout=4000)
    require(not denied)
    result['added'] = None
    if page.evaluate(PICK, target) != 'clicked':
        result.update(added=False, message='Výber je prekrytý, zmenil sa kurz alebo uplynul čas. Nič som nepridal.')
        return
    require(not denied)
    proof = dict(target, verify=True)
    page.wait_for_function(PICK, arg=proof, timeout=8000)
    page.wait_for_timeout(300)
    require(not denied and page.evaluate(PICK, proof) is True and not denied)
    result.update(added=True, editable=True, message=f"Tiket: {target['market_name']} · "
                  f"{target.get('label') or target['selection_name']} · {quote['price']:.2f}. "
                  "Výber je na tikete, vklad je upraviteľný. Skontroluj predvolenú sumu.")


def nike_detail(response, leg):
    data = response.json()
    event, = [e for e in data['sportEvents'] if e['sportEventId'] == leg['fixture']]
    bet, = [b for b in data['bets'] if b['betId'] == leg['market_id']]
    require(event['isLive'] is False and event['tournamentId'] == leg['competition_id']
            and event['tournamentName'].strip() == leg['native_competition']
            and ' - '.join(event['participants']) == leg['event_name'].replace(' – ', ' - ')
            and bet['sportEventId'] == leg['fixture'] and str(bet['marketId']) == leg['type_id']
            and bet['header'] == leg['market_name'] == 'Zápas' and bet['game'] == 'Prematch'
            and bet['bettingState'] == 'RUNNING' and leg['selection_id'] in ('49', '88', '50', '51', '52', '53'))
    cell, = [c for row in bet['selectionGrid'] for c in row
             if c['type'] == 'selection' and str(c['tip']) == leg['selection_id']]
    require(cell['name'] == leg['selection_name'] and cell['enabled'] is True and cell['locked'] is False)
    return dict(expiration=event['expiration'], native_price=cell['odds'])


def decline_optional(page, book, denied):
    if book == 'Synottip':
        customize = page.locator('#CybotCookiebotDialogBodyLevelButtonCustomize')
        refuse = page.locator('#CybotCookiebotDialogBodyButtonDecline')
    else:
        customize = None
        refuse = page.locator('button.uc-deny-button').filter(has_text=re.compile('odmietnuť|len nevyhnutné', re.I))
    try:
        (customize or refuse).wait_for(timeout=2500)
    except BrowserTimeout:
        return
    require(not denied)
    if customize and not refuse.is_visible():
        customize.click(timeout=2500)
        prefix = 'CybotCookiebotDialogBodyLevelButton'
        for category in ('Preferences', 'Statistics', 'Marketing'):
            control = page.locator('#' + prefix + category + 'Inline')
            if control.is_checked():
                require(not denied)
                control.uncheck(timeout=2500)
        require(not page.locator('#CybotCookiebotDialog input:enabled:checked').count())
    require(not denied)
    refuse.click(timeout=2500)
    refuse.wait_for(state='hidden', timeout=2500)


def inspect_attempt(page, leg):
    book = leg['bookmaker']
    url = leg['deep_link']['event_url']
    result = dict(added=False, message='Zápas alebo pôvodný výber sa nepodarilo jednoznačne potvrdiť.')
    denied = watch_access(page, leg)
    try:
        if url == HOME[book]:
            response = page.goto(url, wait_until='domcontentloaded', timeout=15000)
            require(response and response.ok and not denied)
            result['message'] = 'Zápas sa nedá potvrdiť. Otvorená ponuka na ručné vyhľadanie.'
        elif book in GUEST:
            open_guest(page, leg, denied, result)
        else:
            details = []
            def observe(response):
                u = urlsplit(response.url)
                if (u.netloc == 'www.nike.sk' and u.path.endswith('/boxes/extended/sport-event-id')
                        and parse_qs(u.query).get('sportEventId') == [leg['fixture']]):
                    details.append(response)
            if book == 'NikeSK':
                page.on('response', observe)
            response = page.goto(url, wait_until='domcontentloaded', timeout=15000)
            if response and (page.url != url or response.request.redirected_from):
                result.update(event=False, message='Presmerovanie mimo pôvodného detailu. Tiket som nezmenil.')
            require(response and response.ok and not denied and page.url == url and not response.request.redirected_from)
            if book == 'NikeSK':
                page.locator('[data-atid=bet-group-view] .bet-left').first.wait_for(timeout=10000)
                decline_optional(page, book, denied)
                result['event'] = page.locator(f'[data-match-id="{leg["fixture"]}"]').count() > 0
            elif book in ('Tipos', 'Synottip'):
                page.locator('.event-detail-title').wait_for(timeout=8000)
                result['event'] = page.locator('.event-detail-title').inner_text().strip() == leg['event_name']
                if book == 'Synottip':
                    decline_optional(page, book, denied)
            elif book == 'FortunaSK':
                teams = leg['event_name'].split(' - ')
                require(len(teams) == 2)
                page.wait_for_function(r"""teams => teams.every(t => document.body.innerText.split('\n').includes(t))""",
                                       arg=teams, timeout=8000)
                result['event'] = page.url == url
                decline_optional(page, book, denied)
            if leg['pick']:
                target = dict(leg, verify=False)
                if book == 'NikeSK':
                    require(result['event'])
                    require(details and not denied)
                    target.update(nike_detail(details[-1], leg))
                elif book in ('Tipos', 'Synottip'):
                    if leg.get('sport') not in MATCH_SPORTS:
                        result['message'] = 'Šport nemá overené označenie trhu. Tiket som nezmenil.'
                        return result
                    target['sport_label'] = MATCH_SPORTS[leg['sport']]
                    require(result['event'] and leg['type_id'] == '19' and leg['market_name'] == 'Zápas'
                            and all(re.fullmatch('[1-9][0-9]*', leg[k]) for k in ('fixture','market_id','selection_id')))
                    if leg['selection_name'] == '0' and leg['role'] == 'draw':
                        target['selection_name'] = 'X'
                require(not denied)
                select_once(page, target, result, denied)
        if result.get('event') and not leg['pick']:
            result['message'] = 'Zápas otvorený. Pôvodný výber nie je potvrdený, tiket sa nezmenil.'
    except (Error, ValueError, TypeError, KeyError, IndexError, AttributeError):
        if result['added'] is None:
            result['message'] = 'Obsah tiketu nepotvrdený. Skontroluj okno, klik sa nezopakuje.'
        elif result.get('event'):
            result['message'] = 'Zápas otvorený, trh alebo výber sa nepodarilo jednoznačne identifikovať.'
    if leg.get('mismatch'):
        result.update(event=None, message='Údaje zápasu sa zmenili. Skontroluj názov, súťaž a čas. Bez výberu.')
    if denied:
        note = f'Stávkovka odmietla načítanie ({denied[0]}).'
        result['message'] = (result['message'] + ' ' + note if result['added'] is not False
                             else note + ' Pokus zastavený.')
    return result


def current_leg(leg):
    current = inspector_get('/api/arb/leg', **{k: leg[k] for k in FIELDS[:5]})
    require(current.get('event_url') == leg['deep_link']['event_url'] and current.get('price') == leg['price']
            and all(current.get(k) == leg[k] for k in FIELDS[7:] + ('type_id',)))
    return current


def open_pick(page, leg):
    require(time.time() < leg['until'])
    if leg['bookmaker'] in ('FortunaSK', 'NikeSK', 'Synottip', 'Tipos'):
        leg = dict(leg, **current_leg(leg))
    return inspect_attempt(page, leg)


@contextmanager
def preview_page(pw, book):
    with pw.chromium.launch(channel='chrome', headless=False, timeout=12000) as browser:
        yield browser.new_page(offline=True)


def preview_card(page):
    page.set_content('<html lang="sk"><title>Ukážka HUD</title><body style="font:18px system-ui;margin:5%">'
                     '<h1>Ukážka HUD</h1><p>Vymyslený zápas bez spojenia so stávkovkou.</p>'
                     '<p>V karte vľavo dole otvor ručný záznam v BetTrackeri. Formulár sa nedá odoslať.</p></body></html>')
    leg = dict(demo=True, routes=['about:blank'], bookmaker='Tipos', event_name='Modrí - Bieli',
               market_name='Víťaz', selection_name='Modrí', price=2.1, stake=50)
    other = dict(bookmaker='Niké', market_name='Víťaz', selection_name='Bieli', price=2.1, stake=50)
    return install_card(page, (leg, [other], ORIGIN + '/operator/bettracker/#hud-demo'))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, message):
        body = json.dumps(message if isinstance(message, dict) else {'message': message}).encode()
        self.send_response(status)
        self.send_header('Access-Control-Allow-Origin', ORIGIN)
        self.send_header('Access-Control-Allow-Methods', 'POST')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        return (self.path in ('/prefill', '/attempt', '/hud', '/profile', '/preview') and self.headers.get_all('Host') == [HOST]
                and self.headers.get_all('Origin') == [ORIGIN])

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
            require(isinstance(request, dict) and request.get('mode', 'MANUAL') == 'MANUAL')
            attempt = self.path == '/attempt'
            private = self.path == '/hud'
            preview = self.path == '/preview'
            profile = self.path == '/profile'
            tick = None
            if preview:
                require(request == {})
                book, slot, launch = None, PREVIEW, preview_page
            elif profile:
                book = request['bookmaker']
                require(set(request) == {'bookmaker'} and book in HOME)
                slot, launch = WINDOWS[book], private_page
            else:
                if attempt:
                    leg = attempt_leg(request)
                else:
                    require(isinstance(request['key'], str) and request['key'] and request['until'] > time.time())
                    leg, card = checked_pick(request, revalidate(request['key']), with_card=True)
                book = leg['bookmaker']
                slot, launch = WINDOWS[book], private_page if private else guest_page
            if not slot.acquire(False):
                return self.reply(409, 'Najprv skontroluj a zatvor predchádzajúce okno tejto stávkovky.')
            window = slot
            with sync_playwright() as pw, launch(pw, book) as page:
                try:
                    if preview:
                        tick = preview_card(page)
                        message = 'Ukážka je otvorená v Chrome. Zatvor ju po skončení testu.'
                    elif profile:
                        response = page.goto(HOME[book], wait_until='domcontentloaded', timeout=15000)
                        require(response and response.ok)
                        message = f'{book}: prihlás sa ručne. Pred kontrolou tiketu zatvor okno profilu.'
                    elif private:
                        denied = watch_access(page, leg)
                        require(time.time() < leg['until'])
                        response = page.goto(card[0]['routes'][-1], wait_until='domcontentloaded', timeout=15000)
                        require(response and response.ok and not response.request.redirected_from and not denied)
                        tick = install_card(page, card)
                        message = 'Kontrola v súkromnom profile. Výber aj podanie sú ručné.'
                    else:
                        message = inspect_attempt(page, leg) if attempt else open_pick(page, leg)
                        if not attempt and message.get('added'):
                            tick = install_card(page, card)
                except (Error, ValueError):
                    self.reply(409, 'Načítanie sa nepodarilo. Skontroluj okno Chrome.' if preview or profile else
                               'Výber nepotvrdený. Skontroluj samostatné okno. Pridanie sa nezopakuje.')
                else:
                    self.reply(200 if preview or profile or private or attempt or message.get('added') is True else 409, message)
                locked = False
                BUSY.release()
                while page.context.pages:
                    page.context.pages[0].wait_for_timeout(400)
                    if tick and not tick():
                        tick = None
        except (Error, OSError, http.client.HTTPException, KeyError, TypeError, ValueError, AttributeError):
            if locked:
                self.reply(409, 'Nepotvrdená príležitosť alebo nedostupný Chrome. Obnov zoznam.')
        finally:
            if window is not None:
                window.release()
            if locked:
                BUSY.release()


if __name__ == '__main__':
    ThreadingHTTPServer(('127.0.0.1', 18791), Handler).serve_forever()
