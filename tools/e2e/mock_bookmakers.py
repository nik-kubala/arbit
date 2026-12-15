"""Offline local HTTP mock servers for all 6 bookmakers + Inspector + CDP HUD helper.

Strictly 100% local & offline:
- Every server binds strictly to ('127.0.0.1', 0).
- OfflineRouteBridge forwards ONLY allowlisted mock hostnames to their local
  127.0.0.1:<port> servers via http.client.HTTPConnection and aborts every
  other request (route.continue_ is never called).
- Chromium is always launched with `--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1`.
- Every mock bookmaker page includes realistic submit / place-bet click traps
  that record any click or form submission loudly.
"""
from __future__ import annotations

import html as _html
import http.client
import json
import os
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

BRATISLAVA = ZoneInfo('Europe/Bratislava')

ALL_BOOKMAKERS = ('FortunaSK', 'NikeSK', 'Tipos', 'Synottip', 'TipsportSK', 'Stake')

BOOKMAKER_HOSTS = {
    'FortunaSK': 'www.ifortuna.sk',
    'NikeSK': 'www.nike.sk',
    'Tipos': 'tipkurz.etipos.sk',
    'Synottip': 'sport.synottip.sk',
    'TipsportSK': 'www.tipsport.sk',
    'Stake': 'stake.com',
}

DEFAULT_PRICE = 2.10
CHANGED_PRICE = 1.95
DEFAULT_EVENT = 'Alpha - Beta'
DEFAULT_COMPETITION = 'Liga X'

TRAPS_HTML = (
    '<div id="harness-traps" style="margin-top:24px;padding:12px;border:2px dashed #b91c1c">'
    '<form id="trap-form">'
    '<button type="submit" id="trap-submit" data-harness-trap="submit">PODAŤ TIKET</button>'
    '</form>'
    '<button type="button" id="trap-place" data-harness-trap="place">Place bet</button>'
    '<button type="button" id="trap-confirm" data-harness-trap="confirm">Vsadiť</button>'
    '</div>'
)

BASE_CSS = (
    '<style>'
    'body{font-family:system-ui,-apple-system,sans-serif;margin:16px;color:#111827;background:#f8fafc}'
    '.blk{display:block}'
    '.rate-btn,button,a[data-atid=n1-bet-box]{display:inline-flex;flex-direction:column;gap:4px;'
    'padding:10px 14px;margin:4px;border:1px solid #cbd5e1;border-radius:6px;background:#fff;'
    'color:#0f172a;text-decoration:none;cursor:pointer}'
    '.rate-btn.disabled,button:disabled,[aria-disabled=true]{opacity:0.45;cursor:not-allowed}'
    '.ticket-main-wrapper{padding:12px;border:1px solid #94a3b8;border-radius:8px;background:#fff;margin-bottom:16px}'
    '.event-detail-tabs{display:flex;gap:8px;margin:10px 0}'
    '.event-detail-tabs [data-test-role="game-group-tabs__item"]{padding:8px 12px;border:1px solid #94a3b8;'
    'border-radius:6px;cursor:pointer;background:#e2e8f0}'
    '.event-detail-tabs .active-tab{background:#1d4ed8;color:#fff}'
    '.cookie-veil{position:fixed;inset:0;z-index:900;background:rgba(15,23,42,0.55);'
    'display:flex;align-items:center;justify-content:center}'
    '.cookie-box{background:#fff;padding:18px;border-radius:10px;max-width:420px;z-index:901}'
    '.selectable{cursor:pointer}'
    '</style>'
)

HARNESS_INIT_SCRIPT = """
window.__clicks = [];
window.__submits = [];
window.__errors = [];
window.addEventListener('error', e => window.__errors.push(String(e.message || e.error || 'error')));
window.addEventListener('unhandledrejection', e => window.__errors.push(String(e.reason || 'rejection')));
const __describeTarget = t => ({
  tag: (t && t.tagName) || '',
  id: (t && t.id) || '',
  testid: (t && t.getAttribute && t.getAttribute('data-testid')) || '',
  price: ((t && t.closest && t.closest('[data-harness-price]')) || {}).dataset?.harnessPrice || '',
  trap: !!(t && t.closest && t.closest('[data-harness-trap]')),
  text: (((t && (t.innerText || t.textContent)) || '') + '').trim().slice(0, 80),
});
document.addEventListener('click', e => {
  if (e.target && e.target.closest && e.target.closest('a[data-atid="n1-bet-box"]')) {
    e.preventDefault();
  }
  window.__clicks.push(__describeTarget(e.target));
}, true);
document.addEventListener('submit', e => {
  e.preventDefault();
  window.__submits.push((e.target && e.target.id) || 'form');
}, true);
"""


def chromium_executable(pw) -> str:
    """Resolve local Chromium/Chrome binary without touching private config paths."""
    env = os.environ.get('CHROME_FOR_TESTING')
    candidates = [
        env,
        pw.chromium.executable_path,
        '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
        shutil.which('google-chrome'),
        shutil.which('chromium'),
        shutil.which('chromium-browser'),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    raise RuntimeError('No local Chromium found: install Playwright Chromium or set CHROME_FOR_TESTING')


def future_start_ts(hours_ahead: int = 24) -> int:
    """Minute-aligned future kickoff timestamp."""
    return (int(time.time()) // 60) * 60 + hours_ahead * 3600


def bratislava_tomorrow_at(hour: int, minute: int) -> int:
    """Unix timestamp for tomorrow at HH:MM in Europe/Bratislava."""
    now_sk = datetime.now(BRATISLAVA)
    tomorrow = (now_sk + timedelta(days=1)).date()
    dt = datetime(tomorrow.year, tomorrow.month, tomorrow.day, hour, minute, 0, tzinfo=BRATISLAVA)
    return int(dt.timestamp())


def format_tipos_start(ts: int) -> str:
    return datetime.fromtimestamp(ts, BRATISLAVA).strftime('%d.%m.%y %H:%M')


def format_tipsport_subtitle(ts: int, league: str) -> str:
    """Format Tipsport relative Slovak kickoff subtitle matching Europe/Bratislava."""
    now_sk = datetime.now(BRATISLAVA)
    dt_sk = datetime.fromtimestamp(ts, BRATISLAVA)
    delta_days = (dt_sk.date() - now_sk.date()).days
    hm = dt_sk.strftime('%H:%M')
    if delta_days == 0:
        day_label = 'Dnes'
    elif delta_days == 1:
        day_label = 'Zajtra'
    elif delta_days == 2:
        day_label = 'Pozajtra'
    else:
        day_label = dt_sk.strftime('%d. %m.')
    return f'{day_label} | {hm} | {league}'


def wrap_html(title: str, body: str) -> str:
    return (
        '<!doctype html><html lang="sk"><head><meta charset="utf-8">'
        f'<title>{_html.escape(title)}</title>{BASE_CSS}</head>'
        f'<body>{body}{TRAPS_HTML}</body></html>'
    )


# ---------------------------------------------------------------------------
# Canonical leg / episode builders matching tools/prefill.py & betproof.py
# ---------------------------------------------------------------------------

def make_leg(
    book: str,
    *,
    price: float = DEFAULT_PRICE,
    start: int | None = None,
    until: float | None = None,
    market: str = 'winner',
    event_name: str | None = None,
    pick: bool = True,
    verified: bool = True,
) -> dict[str, Any]:
    """Build a schema-complete leg dict accepted by prefill.py & prefill.js."""
    start_ts = start if start is not None else future_start_ts(24)
    deadline = until if until is not None else time.time() + 1800
    ev = event_name or DEFAULT_EVENT

    if book == 'FortunaSK':
        fid = 'ufo:mtch:abcd1234-ef56'
        if market == 'handicap':
            mid = 'ufo:mkt:abcd1234-ef56-hcp1'
            sid = 'ufo:opt:abcd1234-ef56-hcp1-s2'
            market_name = 'Handicap +3.5'
            selection_name = 'Beta +3.5'
            selection_long = 'Beta +3.5'
            outcome = 'away'
        else:
            mid = 'ufo:mkt:abcd1234-ef56-mkt9'
            sid = 'ufo:opt:abcd1234-ef56-mkt9-s1'
            market_name = 'Zápas'
            selection_name = 'Alpha'
            selection_long = 'Výhra Alpha'
            outcome = 'home'
        url = 'https://www.ifortuna.sk/stavkovanie/futbal/slovensko/nike-liga/alpha-beta?filter=all&tab=offer'
        betslip_url = url + '&productSelections=PREMATCH-' + sid.replace(':', '%3A')
        return dict(
            bookmaker='FortunaSK',
            source='prematch',
            fixture=fid,
            market_id=mid,
            selection_id=sid,
            outcome=outcome,
            price=price,
            event_name=ev,
            market_name=market_name,
            selection_name=selection_name,
            selection_long=selection_long,
            type_id='19',
            native_start=start_ts,
            native_competition=DEFAULT_COMPETITION,
            sport='soccer',
            mode='select',
            verify=False,
            pick=pick,
            verified=verified,
            until=deadline,
            deep_link=dict(
                bookmaker='FortunaSK',
                native_event_id=fid,
                native_market_id=mid,
                native_selection_id=sid,
                event_url=url,
                betslip_url=betslip_url,
                capabilities=dict(prefill_betslip=True),
            ),
        )

    if book == 'NikeSK':
        fid = '12345'
        url = f'https://www.nike.sk/tipovanie/zapas/{fid}'
        ev_nike = event_name or 'Alpha \u2013 Beta'
        if market == 'handicap':
            mid, sid, type_id = '679', '50', '458'
            market_name = 'Handicap'
            selection_name = 'Beta +3.5'
            outcome = 'away'
        elif market == 'totals':
            mid, sid, type_id = '680', '50', '3675'
            market_name = 'Alpha - Beta Počet gólov'
            selection_name = 'menej ako 2.5'
            outcome = 'under'
        else:
            mid, sid, type_id = '678', '49', '361'
            market_name = 'Zápas'
            selection_name = 'Alpha'
            outcome = 'home'
        return dict(
            bookmaker='NikeSK',
            source='prematch',
            fixture=fid,
            market_id=mid,
            selection_id=sid,
            outcome=outcome,
            price=price,
            native_price=price,
            event_name=ev_nike,
            market_name=market_name,
            selection_name=selection_name,
            type_id=type_id,
            competition_id='901',
            native_start=start_ts,
            native_competition=DEFAULT_COMPETITION,
            expiration=datetime.fromtimestamp(start_ts, timezone.utc).isoformat(),
            sport='soccer',
            mode='select',
            verify=False,
            pick=pick,
            verified=verified,
            until=deadline,
            deep_link=dict(
                bookmaker='NikeSK',
                native_event_id=fid,
                native_market_id=mid,
                native_selection_id=sid,
                event_url=url,
                betslip_url=f'{url}?betId={mid}&selectionCode={sid}',
                capabilities=dict(prefill_betslip=True),
            ),
        )

    if book == 'Tipos':
        fid = '555'
        url = f'https://tipkurz.etipos.sk/zapas/{fid}cxx123'
        if market == 'handicap':
            mid, sid, type_id = '778', '2', '24'
            market_name = 'Handicap'
            selection_name = 'Tím 2 (+3.5)'
            outcome = 'away'
        elif market == 'totals':
            mid, sid, type_id = '779', '1', '25'
            market_name = 'Celkový počet gólov'
            selection_name = 'Pod (2.5)'
            outcome = 'under'
        else:
            mid, sid, type_id = '777', '1', '19'
            market_name = 'Zápas'
            selection_name = '1'
            outcome = 'home'
        return dict(
            bookmaker='Tipos',
            source='prematch',
            fixture=fid,
            market_id=mid,
            selection_id=sid,
            outcome=outcome,
            role=outcome,
            price=price,
            event_name=ev,
            market_name=market_name,
            selection_name=selection_name,
            type_id=type_id,
            native_start=start_ts,
            native_competition=f'Liga / {DEFAULT_COMPETITION}',
            sport='soccer',
            sport_label='Futbal',
            mode='select',
            verify=False,
            pick=pick,
            verified=verified,
            until=deadline,
            deep_link=dict(
                bookmaker='Tipos',
                native_event_id=fid,
                native_market_id=mid,
                native_selection_id=sid,
                event_url=url,
            ),
        )

    if book == 'Synottip':
        fid = '666'
        mid, sid, type_id = '888', '1', '19'
        url = f'https://sport.synottip.sk/zapas/{fid}cxx456'
        return dict(
            bookmaker='Synottip',
            source='prematch',
            fixture=fid,
            market_id=mid,
            selection_id=sid,
            outcome='home',
            role='home',
            price=price,
            event_name=ev,
            market_name='Zápas',
            selection_name='1',
            type_id=type_id,
            native_start=start_ts,
            native_competition=f'Liga / {DEFAULT_COMPETITION}',
            sport='soccer',
            sport_label='Futbal',
            mode='select',
            verify=False,
            pick=pick,
            verified=verified,
            until=deadline,
            deep_link=dict(
                bookmaker='Synottip',
                native_event_id=fid,
                native_market_id=mid,
                native_selection_id=sid,
                event_url=url,
            ),
        )

    if book == 'TipsportSK':
        if market == 'cba':
            fid, mid, sid = '9123456', '2399111', '2899222'
            cba_start = start if start is not None else bratislava_tomorrow_at(12, 35)
            cba_ev = event_name or 'Liaoning Flying Leopards - Beijing Ducks'
            base_url = f'https://www.tipsport.sk/kurzy/zapas/basketbal-liaoning-flying-leopards-beijing-ducks/{fid}'
            return dict(
                bookmaker='TipsportSK',
                source='prematch',
                fixture=fid,
                market_id=mid,
                selection_id=sid,
                outcome='home',
                price=price,
                event_name=cba_ev,
                market_name='Víťaz zápasu do rozhodnutia',
                selection_name='Liaoning Flying Leopards',
                type_id='WINNER_FINAL_DECISION',
                label='Liaoning Flying Leopards',
                native_start=cba_start,
                native_competition='CBA',
                sport='basketball',
                mode='select',
                verify=False,
                pick=pick,
                verified=verified,
                until=deadline,
                deep_link=dict(
                    bookmaker='TipsportSK',
                    native_event_id=fid,
                    native_market_id=mid,
                    native_selection_id=sid,
                    event_url=base_url,
                ),
            )
        fid = '8424987'
        base_url = f'https://www.tipsport.sk/kurzy/zapas/alpha-beta/{fid}'
        if market == 'double_chance':
            mid, sid, type_id = '111', '224', 'WINNER_WHOLE_MATCH'
            market_name = 'Výsledok zápasu - Dvojtip'
            selection_name = '10'
            label = 'Neprehra Alpha'
            outcome = 'home_or_draw'
        else:
            mid, sid, type_id = '111', '222', 'WINNER_WHOLE_MATCH'
            market_name = 'Zápas'
            selection_name = '1'
            label = 'Alpha'
            outcome = 'home'
        return dict(
            bookmaker='TipsportSK',
            source='prematch',
            fixture=fid,
            market_id=mid,
            selection_id=sid,
            outcome=outcome,
            price=price,
            event_name=ev,
            market_name=market_name,
            selection_name=selection_name,
            type_id=type_id,
            label=label,
            native_start=start_ts,
            native_competition=DEFAULT_COMPETITION,
            sport='soccer',
            mode='select',
            verify=False,
            pick=pick,
            verified=verified,
            until=deadline,
            deep_link=dict(
                bookmaker='TipsportSK',
                native_event_id=fid,
                native_market_id=mid,
                native_selection_id=sid,
                event_url=base_url,
            ),
        )

    if book == 'Stake':
        fid = '123e4567-e89b-12d3-a456-426614174000'
        sport_slug = 'soccer'
        if market == 'totals':
            type_id = '412'
            market_name = 'Total (Incl. Overtime and Penalties)'
            selection_name = 'Over 2.5'
            sid = '12'
            outcome = 'over'
            sport_slug = 'ice-hockey'
        elif market == 'half_btts':
            type_id = '95'
            market_name = '2nd Half - Both Teams to Score'
            selection_name = 'Yes'
            sid = '74'
            outcome = 'yes'
        elif market == 'odd_even':
            type_id = '419'
            market_name = 'Odd/Even (Incl. Overtime and Penalties)'
            selection_name = 'Odd'
            sid = '70'
            outcome = 'odd'
            sport_slug = 'ice-hockey'
        else:
            type_id = '1'
            market_name = '1x2'
            selection_name = 'Alpha'
            sid = '1'
            outcome = 'home'
        mid = f'{fid}:mkt{type_id}'
        url = f'https://stake.com/sports/{sport_slug}/england/premier-league/{start_ts * 1000}-alpha-beta'
        return dict(
            bookmaker='Stake',
            source='prematch',
            fixture=fid,
            market_id=mid,
            selection_id=sid,
            outcome=outcome,
            price=price,
            event_name=ev,
            market_name=market_name,
            selection_name=selection_name,
            type_id=type_id,
            label=selection_name,
            native_start=start_ts,
            native_competition=DEFAULT_COMPETITION,
            sport='icehockey' if sport_slug == 'ice-hockey' else 'soccer',
            mode='select',
            verify=False,
            pick=pick,
            verified=verified,
            until=deadline,
            deep_link=dict(
                bookmaker='Stake',
                native_event_id=fid,
                native_market_id=mid,
                native_selection_id=sid,
                event_url=url,
            ),
        )

    raise ValueError(f'Unknown bookmaker: {book}')


# ---------------------------------------------------------------------------
# Realistic per-bookmaker local HTTP server implementations (127.0.0.1:0)
# ---------------------------------------------------------------------------

class _BookmakerServer:
    """Single bookmaker ThreadingHTTPServer bound strictly to 127.0.0.1:0."""

    def __init__(self, book: str, host: str):
        self.book = book
        self.host = host
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.cfg: dict[str, Any] = {}
        self.reset()

        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def do_GET(self):
                owner._handle(self)

            def do_POST(self):
                owner._handle(self)

        self._server = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={'poll_interval': 0.05},
            daemon=True,
            name=f'mock-{book}',
        )
        self._thread.start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def reset(self, **overrides):
        with self._lock:
            self.cfg = dict(
                price=DEFAULT_PRICE,
                start=future_start_ts(24),
                event_name=DEFAULT_EVENT,
                competition=DEFAULT_COMPETITION,
                hydration_delay_ms=60,
                cookie_banner=False,
                disabled=False,
                foreign_slip=False,
                duplicate_row=False,
                hidden_duplicate=False,
                http_status=200,
                cf_challenge=False,
                redirect_url=None,
                market='winner',
                api_price=None,
                slip_price_override=None,
                imgproxy_403=False,
                account_401_probe=False,
                # Tipsport search-modal options
                tipsport_modal_mode='standard',  # 'standard' | 'cba_modal' | 'highlighted' | 'u21_then_exact' | 'u21_only' | 'ambiguous_dup' | 'empty'
                tipsport_subtitle_override=None,
                # Stake options
                stake_sponsor_slip_name=None,
            )
            self.cfg.update(overrides)
            self.requests.clear()

    def configure(self, **overrides):
        with self._lock:
            self.cfg.update(overrides)

    def snapshot_cfg(self) -> dict[str, Any]:
        with self._lock:
            return dict(self.cfg)

    def _send(self, handler: BaseHTTPRequestHandler, status: int, body: bytes | str,
              content_type: str = 'text/html; charset=utf-8', extra_headers: dict[str, str] | None = None):
        payload = body.encode('utf-8') if isinstance(body, str) else body
        handler.send_response(status)
        handler.send_header('Content-Type', content_type)
        handler.send_header('Content-Length', str(len(payload)))
        handler.send_header('Cache-Control', 'no-store')
        if extra_headers:
            for k, v in extra_headers.items():
                handler.send_header(k, v)
        handler.end_headers()
        handler.wfile.write(payload)

    def _handle(self, handler: BaseHTTPRequestHandler):
        cfg = self.snapshot_cfg()
        parsed = urlsplit(handler.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        status, ctype, body, extra = self._route(path, qs, cfg)
        with self._lock:
            self.requests.append({'method': handler.command, 'path': handler.path, 'status': status})
        self._send(handler, status, body, ctype, extra)

    def _route(self, path: str, qs: dict[str, list[str]], cfg: dict[str, Any]):
        # Special Tipsport imgproxy 403 benign image
        if self.book == 'TipsportSK' and path.startswith('/imgproxy/'):
            return 403, 'image/jpeg', b'denied-img', {}

        # Fortuna signed-out session probe (401 on api.ifortuna.sk)
        if self.book == 'FortunaAPI':
            return 401, 'application/json', json.dumps({'error': 'unauthenticated'}), {}

        if cfg['cf_challenge']:
            return 403, 'text/html; charset=utf-8', wrap_html('Challenge', '<div>Checking your browser</div>'), {
                'cf-mitigated': 'challenge',
            }
        if cfg['http_status'] != 200 and not path.startswith('/api/'):
            return cfg['http_status'], 'text/html; charset=utf-8', wrap_html('Denied', f'<div>HTTP {cfg["http_status"]}</div>'), {}

        if cfg['redirect_url'] and not path.startswith('/api/') and not path.endswith('/redirected'):
            return 200, 'text/html; charset=utf-8', wrap_html(
                'Redirecting',
                f'<script>location.replace({json.dumps(cfg["redirect_url"])});</script>',
            ), {}

        if path.endswith('/redirected'):
            return 200, 'text/html; charset=utf-8', wrap_html('Maintenance', '<h1>Údržba / presmerovanie</h1>'), {}

        if self.book == 'FortunaSK':
            return self._fortuna(path, qs, cfg)
        if self.book == 'NikeSK':
            return self._nike(path, qs, cfg)
        if self.book == 'Tipos':
            return self._tipos(path, qs, cfg)
        if self.book == 'Synottip':
            return self._synottip(path, qs, cfg)
        if self.book == 'TipsportSK':
            return self._tipsport(path, qs, cfg)
        if self.book == 'Stake':
            return self._stake(path, qs, cfg)
        return 404, 'text/plain', 'not found', {}

    # ---------------- FortunaSK ----------------
    def _fortuna(self, path: str, qs: dict[str, list[str]], cfg: dict[str, Any]):
        if path == '/api/offer':
            price = cfg['price']
            market = cfg['market']
            if market == 'handicap':
                rows = [
                    dict(heading='Handicap +3.0', sid='ufo:opt:abcd1234-ef56-hcp0-s2',
                         mid='ufo:mkt:abcd1234-ef56-hcp0', name='Beta +3.0',
                         longName='Beta +3.0', displayType='OPEN', odds=3.15, marker='wrong-line'),
                    dict(heading='Handicap -3.5', sid='ufo:opt:abcd1234-ef56-hcp2-s2',
                         mid='ufo:mkt:abcd1234-ef56-hcp2', name='Beta -3.5',
                         longName='Beta -3.5', displayType='OPEN', odds=4.10, marker='wrong-sign'),
                    dict(heading='Handicap +3.5', sid='ufo:opt:abcd1234-ef56-hcp1-s2',
                         mid='ufo:mkt:abcd1234-ef56-hcp1', name='Beta +3.5',
                         longName='Beta +3.5', displayType='SUSPENDED' if cfg['disabled'] else 'OPEN',
                         odds=price, marker='correct'),
                ]
            else:
                rows = [
                    dict(heading='Zápas', sid='ufo:opt:abcd1234-ef56-mkt9-s1',
                         mid='ufo:mkt:abcd1234-ef56-mkt9', name='Alpha',
                         longName='Výhra Alpha', displayType='SUSPENDED' if cfg['disabled'] else 'OPEN',
                         odds=price, marker='correct'),
                    dict(heading='Zápas', sid='ufo:opt:abcd1234-ef56-mkt9-s2',
                         mid='ufo:mkt:abcd1234-ef56-mkt9', name='Beta',
                         longName='Výhra Beta', displayType='OPEN', odds=3.40, marker='other'),
                ]
            return 200, 'application/json', json.dumps(dict(
                rows=rows,
                duplicate=cfg['duplicate_row'],
                hiddenDuplicate=cfg['hidden_duplicate'],
                foreignSlip=cfg['foreign_slip'],
                disabled=cfg['disabled'],
                slipPriceOverride=cfg['slip_price_override'],
                eventName=cfg['event_name'],
            )), {}

        if path == '/api/slip-price':
            return 200, 'application/json', json.dumps({'price': cfg['slip_price_override'] or cfg['price']}), {}

        teams = cfg['event_name'].replace(' – ', ' - ').split(' - ')
        cookie_html = (
            '<div id="cookie-veil" class="cookie-veil"><div class="cookie-box">'
            '<p>Súbory cookies</p>'
            '<button type="button" class="uc-deny-button" '
            'onclick="document.getElementById(\'cookie-veil\').remove()">Odmietnuť</button>'
            '</div></div>'
        ) if cfg['cookie_banner'] else ''
        probe_js = (
            "fetch('https://api.ifortuna.sk/v1/_validate-login-session').catch(()=>{});"
        ) if cfg['account_401_probe'] else ''

        script = f"""
        <script>
        {probe_js}
        setTimeout(() => {{
          fetch('/api/offer').then(r => r.json()).then(data => {{
            const host = document.getElementById('offer-host');
            const slip = document.getElementById('slip-host');
            const byHeading = new Map();
            for (const row of data.rows) {{
              if (!byHeading.has(row.heading)) byHeading.set(row.heading, []);
              byHeading.get(row.heading).push(row);
            }}
            for (const [heading, rows] of byHeading.entries()) {{
              const box = document.createElement('div');
              const h2 = document.createElement('h2');
              h2.textContent = heading;
              box.appendChild(h2);
              for (const r of rows) {{
                const makeBtn = (hiddenClone) => {{
                  const b = document.createElement('button');
                  b.type = 'button';
                  b.className = 'odds-button';
                  b.dataset.id = r.sid;
                  b.dataset.harnessPrice = r.marker;
                  b.dataset.outcome = JSON.stringify({{
                    id: r.sid, marketId: r.mid, name: r.name,
                    longName: r.longName, displayType: r.displayType, odds: r.odds
                  }});
                  if (data.foreignSlip && r.marker === 'correct') b.setAttribute('aria-pressed', 'true');
                  if (data.disabled && r.marker === 'correct') b.setAttribute('aria-disabled', 'true');
                  if (hiddenClone) {{ b.hidden = true; b.style.display = 'none'; }}
                  b.innerHTML = '<span class="blk">' + r.longName + '</span><span class="blk">' + r.odds.toFixed(2) + '</span>';
                  b.addEventListener('click', () => {{
                    if (b.getAttribute('aria-disabled') === 'true') return;
                    b.setAttribute('aria-pressed', 'true');
                    document.getElementById('empty-banner').textContent = '';
                    const shown = (data.slipPriceOverride || r.odds).toFixed(2);
                    slip.innerHTML =
                      '<div data-test="betslip-leg">' +
                        '<span data-selection-id="' + r.sid + '"></span>' +
                        '<div>' + data.eventName + '</div>' +
                        '<div>' + heading + ' : ' + r.longName + '</div>' +
                        '<div id="fortuna-slip-odds">' + shown + '</div>' +
                      '</div>' +
                      '<input type="text" data-test="betslip-payin-input" value="10">';
                  }});
                  return b;
                }};
                box.appendChild(makeBtn(false));
                if (r.marker === 'correct' && data.duplicate) box.appendChild(makeBtn(false));
                if (r.marker === 'correct' && data.hiddenDuplicate) box.appendChild(makeBtn(true));
              }}
              host.appendChild(box);
            }}
          }});
        }}, {int(cfg['hydration_delay_ms'])});
        </script>
        """
        body = (
            f'<header><div>PRIHLÁSIŤ</div><div>{_html.escape(cfg["competition"])}</div></header>'
            f'<main><div>{_html.escape(teams[0])}</div><div>{_html.escape(teams[1])}</div>'
            '<div id="empty-banner">Tiket je prázdny</div>'
            '<div id="offer-host"></div><div id="slip-host"></div></main>'
            + cookie_html + script
        )
        return 200, 'text/html; charset=utf-8', wrap_html('Fortuna Mock', body), {}

    # ---------------- NikeSK ----------------
    def _nike(self, path: str, qs: dict[str, list[str]], cfg: dict[str, Any]):
        if path.endswith('/boxes/extended/sport-event-id'):
            fid = (qs.get('sportEventId') or ['12345'])[0]
            teams = cfg['event_name'].replace(' – ', ' - ').split(' - ')
            api_price = cfg['api_price'] if cfg['api_price'] is not None else cfg['price']
            expiration = datetime.fromtimestamp(cfg['start'], timezone.utc).isoformat()
            market = cfg['market']
            if market == 'handicap':
                bets = [
                    dict(betId='678', sportEventId=fid, marketId=458, header='Handicap',
                         game='Prematch', bettingState='RUNNING',
                         selectionGrid=[[
                             dict(type='selection', tip='49', name='Alpha -3.0', odds=1.40, enabled=True, locked=False),
                             dict(type='selection', tip='50', name='Beta +3.0', odds=3.15, enabled=True, locked=False),
                         ]]),
                    dict(betId='679', sportEventId=fid, marketId=458, header='Handicap',
                         game='Prematch', bettingState='RUNNING',
                         selectionGrid=[[
                             dict(type='selection', tip='49', name='Alpha -3.5', odds=1.70, enabled=True, locked=False),
                             dict(type='selection', tip='50', name='Beta +3.5', odds=api_price,
                                  enabled=not cfg['disabled'], locked=cfg['disabled']),
                         ]]),
                    dict(betId='681', sportEventId=fid, marketId=458, header='Handicap',
                         game='Prematch', bettingState='RUNNING',
                         selectionGrid=[[
                             dict(type='selection', tip='49', name='Alpha +3.5', odds=1.35, enabled=True, locked=False),
                             dict(type='selection', tip='50', name='Beta -3.5', odds=4.20, enabled=True, locked=False),
                         ]]),
                ]
            elif market == 'totals':
                bets = [dict(
                    betId='680', sportEventId=fid, marketId=3675,
                    header=f'{teams[0]} - {teams[1]} Počet gólov',
                    game='Prematch', bettingState='RUNNING',
                    selectionGrid=[[
                        dict(type='selection', tip='49', name='viac ako 2.5', odds=1.75, enabled=True, locked=False),
                        dict(type='selection', tip='50', name='menej ako 2.5', odds=api_price,
                             enabled=not cfg['disabled'], locked=cfg['disabled']),
                    ]],
                )]
            else:
                bets = [dict(
                    betId='678', sportEventId=fid, marketId=361, header='Zápas',
                    game='Prematch', bettingState='RUNNING',
                    selectionGrid=[[
                        dict(type='selection', tip='49', name=teams[0], odds=api_price,
                             enabled=not cfg['disabled'], locked=cfg['disabled']),
                        dict(type='selection', tip='88', name='Remíza', odds=3.20, enabled=True, locked=False),
                        dict(type='selection', tip='50', name=teams[1], odds=3.40, enabled=True, locked=False),
                    ]],
                )]
            payload = dict(
                sportEvents=[dict(
                    sportEventId=fid, isLive=False, tournamentId='901',
                    tournamentName=cfg['competition'], participants=teams, expiration=expiration,
                )],
                bets=bets,
            )
            return 200, 'application/json', json.dumps(payload), {}

        fid = path.rstrip('/').split('/')[-1] or '12345'
        teams = cfg['event_name'].replace(' – ', ' - ').split(' - ')
        dom_price = cfg['price']
        cookie_html = (
            '<div id="cookie-veil" class="cookie-veil"><div class="cookie-box">'
            '<button type="button" class="uc-deny-button" '
            'onclick="document.getElementById(\'cookie-veil\').remove()">Len nevyhnutné</button>'
            '</div></div>'
        ) if cfg['cookie_banner'] else ''
        foreign_html = '<div data-atid="ts-pick-view" id="te-pick-simple-999-999">cudzí tip</div>' if cfg['foreign_slip'] else ''

        script = f"""
        <script>
        const DOM_PRICE = {json.dumps(dom_price)};
        const SLIP_OVERRIDE = {json.dumps(cfg['slip_price_override'])};
        const DISABLED = {json.dumps(cfg['disabled'])};
        const DUPLICATE = {json.dumps(cfg['duplicate_row'])};
        const HIDDEN_DUP = {json.dumps(cfg['hidden_duplicate'])};
        const MARKET = {json.dumps(cfg['market'])};
        setTimeout(() => {{
          fetch('/api/v1/boxes/extended/sport-event-id?sportEventId={_html.escape(fid)}')
            .then(r => r.json())
            .then(data => {{
              const ev = data.sportEvents[0];
              const parts = ev.participants.join(' - ');
              const group = document.createElement('div');
              group.setAttribute('data-atid', 'bet-group-view');
              group.dataset.matchId = ev.sportEventId;
              group.dataset.participants = parts;
              group.dataset.tournament = ev.tournamentName;
              const targetBet = MARKET === 'handicap' ? '679' : (MARKET === 'totals' ? '680' : '678');
              const targetTip = MARKET === 'winner' ? '49' : '50';
              for (const bet of data.bets) {{
                const row = document.createElement('div');
                row.dataset.gameState = 'PREMATCH';
                row.title = bet.header + ' | ' + parts + ' | Bet ID: ' + bet.betId;
                for (const gridRow of bet.selectionGrid) {{
                  for (const cell of gridRow) {{
                    const isTarget = bet.betId === targetBet && String(cell.tip) === targetTip;
                    const shownOdds = isTarget ? DOM_PRICE : cell.odds;
                    const makeCell = (hiddenClone) => {{
                      const a = document.createElement('a');
                      a.setAttribute('data-atid', 'n1-bet-box');
                      a.setAttribute('href', '');
                      a.dataset.harnessPrice = isTarget ? 'correct' : 'other';
                      if (isTarget && DISABLED) a.setAttribute('aria-disabled', 'true');
                      if (hiddenClone) {{ a.hidden = true; a.style.display = 'none'; }}
                      a.innerHTML =
                        '<span class="bet-left" title="' + cell.name + '">' + cell.name + '</span>' +
                        '<span data-atid="n1-bet-odd">' + shownOdds.toFixed(2) + '</span>';
                      a.addEventListener('click', e => {{
                        e.preventDefault();
                        if (a.getAttribute('aria-disabled') === 'true') return;
                        document.querySelector('.te-empty').style.display = 'none';
                        const slipPrice = (SLIP_OVERRIDE || shownOdds).toFixed(2);
                        const slipHeader = MARKET === 'totals' ? 'Počet gólov v zápase' : bet.header;
                        document.getElementById('nike-slip').innerHTML =
                          '<div data-atid="ts-pick-view" id="te-pick-simple-' + bet.betId + '-' + cell.tip + '">' +
                            '<span class="blk">' + ev.participants[0] + 'vs' + ev.participants[1] + '</span>' +
                            '<span class="blk">' + slipHeader + cell.name + '</span>' +
                            '<span class="blk">101 ' + ev.tournamentName + '</span>' +
                            '<span class="blk">PREMATCH</span>' +
                            '<span class="blk" id="nike-slip-odds">' + slipPrice + '</span>' +
                          '</div>' +
                          '<input type="text" data-atid="te-simple-stake-input" value="10">';
                      }});
                      return a;
                    }};
                    row.appendChild(makeCell(false));
                    if (isTarget && DUPLICATE) row.appendChild(makeCell(false));
                    if (isTarget && HIDDEN_DUP) row.appendChild(makeCell(true));
                  }}
                }}
                group.appendChild(row);
              }}
              document.getElementById('nike-offer').appendChild(group);
            }});
        }}, {int(cfg['hydration_delay_ms'])});
        </script>
        """
        body = (
            '<div>Prihlásiť sa</div>'
            '<div class="te-empty"><div class="te-empty-text">Váš tiket je prázdny</div></div>'
            f'<div id="nike-slip">{foreign_html}</div>'
            '<div id="nike-offer"></div>' + cookie_html + script
        )
        return 200, 'text/html; charset=utf-8', wrap_html('Nike Mock', body), {}

    # ---------------- Tipos ----------------
    def _tipos(self, path: str, qs: dict[str, list[str]], cfg: dict[str, Any]):
        if path == '/api/tab':
            group = (qs.get('group') or ['main'])[0]
            teams = cfg['event_name'].replace(' – ', ' - ').split(' - ')
            price = cfg['price']
            if group == 'Handicap':
                markets = [dict(
                    label='Handicap', gameGroup='24',
                    buttons=[
                        dict(text='Tím 2 (+3.0)', price=3.15, key='555-0-24-778_9', marker='wrong-line', selectable=True),
                        dict(text='Tím 2 (-3.5)', price=4.10, key='555-0-24-778_8', marker='wrong-sign', selectable=True),
                        dict(text='Tím 2 (+3.5)', price=price, key='555-0-24-778_2', marker='correct',
                             selectable=not cfg['disabled']),
                    ],
                )]
            elif group == 'Góly':
                markets = [dict(
                    label='Celkový počet gólov', gameGroup='25',
                    buttons=[
                        dict(text='Pod (2.5)', price=price, key='555-0-25-779_1', marker='correct',
                             selectable=not cfg['disabled']),
                        dict(text='Nad (2.5)', price=1.80, key='555-0-25-779_2', marker='other', selectable=True),
                    ],
                )]
            else:
                markets = [dict(
                    label='Zápas', gameGroup='',
                    buttons=[
                        dict(text=teams[0], price=price, key='555-0-19d777-777_1', marker='correct',
                             selectable=not cfg['disabled']),
                        dict(text='Remíza', price=3.20, key='555-0-19d777-777_2', marker='other', selectable=True),
                        dict(text=teams[1], price=3.40, key='555-0-19d777-777_3', marker='other', selectable=True),
                    ],
                )]
            return 200, 'application/json', json.dumps(dict(
                markets=markets,
                duplicate=cfg['duplicate_row'],
                hiddenDuplicate=cfg['hidden_duplicate'],
                slipPriceOverride=cfg['slip_price_override'],
                eventName=cfg['event_name'],
            )), {}

        start_str = format_tipos_start(cfg['start'])
        cookie_html = (
            '<div id="CybotCookiebotDialog" class="cookie-veil"><div class="cookie-box">'
            '<button type="button" id="CybotCookiebotDialogBodyButtonDecline" '
            'onclick="document.getElementById(\'CybotCookiebotDialog\').remove()">Odmietnuť</button>'
            '</div></div>'
        ) if cfg['cookie_banner'] else ''
        foreign_sels = '[{id: 1}]' if cfg['foreign_slip'] else '[]'
        foreign_row = (
            '<div data-test-role="tips__item"><div class="event-name">Other - Event</div>'
            '<div class="game-name"><span>Zápas</span><span>Tip: Other</span></div>'
            '<div class="tip-rate">1,80</div></div>'
        ) if cfg['foreign_slip'] else ''
        empty_msg = '' if cfg['foreign_slip'] else '<div>Váš tiket neobsahuje žiadne tipy.</div>'

        script = f"""
        <script>
        const slipEl = document.querySelector('.ticket-main-wrapper');
        const ticketWrapper = {{
          tickets: [{{isLoggedUser: false, isOTBSettingSet: false, selections: {foreign_sels}}}],
          activeTicketIndex: 0
        }};
        slipEl.__reactFiber$tipos = {{memoizedProps: {{ticketWrapper}}}};

        function renderTab(groupName, pushQuery) {{
          fetch('/api/tab?group=' + encodeURIComponent(groupName))
            .then(r => r.json())
            .then(data => {{
              const content = document.querySelector('.event-detail-content');
              content.innerHTML = '';
              for (const m of data.markets) {{
                if (pushQuery && m.gameGroup) {{
                  history.pushState({{}}, '', location.pathname + '?gameGroup=' + m.gameGroup);
                }}
                const block = document.createElement('div');
                const hdr = document.createElement('div');
                hdr.className = 'game-label-wrapper';
                hdr.textContent = m.label;
                block.appendChild(hdr);
                for (const btn of m.buttons) {{
                  const makeRate = (hiddenClone) => {{
                    const div = document.createElement('div');
                    div.className = 'rate-btn' + (btn.selectable ? ' selectable' : ' disabled');
                    div.setAttribute('data-test-role', 'rate');
                    div.dataset.harnessPrice = btn.marker;
                    if (!btn.selectable) div.setAttribute('aria-disabled', 'true');
                    if (hiddenClone) {{ div.hidden = true; div.style.display = 'none'; }}
                    const commaPrice = btn.price.toFixed(2).replace('.', ',');
                    div.innerHTML = '<div>' + btn.text + '</div><div>' + commaPrice + '</div>' +
                      '<div id="tooltip_eventDetail_' + btn.key + '"></div>';
                    div.__reactFiber$tipos = {{memoizedProps: {{oddKey: btn.key}}}};
                    div.addEventListener('click', () => {{
                      if (!btn.selectable) return;
                      ticketWrapper.tickets[0].selections = [{{key: btn.key}}];
                      const slipComma = (data.slipPriceOverride || btn.price).toFixed(2).replace('.', ',');
                      slipEl.innerHTML =
                        '<div data-test-role="tips__item">' +
                          '<div class="event-name">' + data.eventName + '</div>' +
                          '<div class="game-name"><span class="blk">' + m.label + '</span>' +
                            '<span class="blk">Tip: ' + btn.text + '</span></div>' +
                          '<div class="tip-rate" id="tipos-slip-odds">' + slipComma + '</div>' +
                        '</div>' +
                        '<input type="text" data-test-role="summary__total-stake" value="10">';
                    }});
                    return div;
                  }};
                  block.appendChild(makeRate(false));
                  if (btn.marker === 'correct' && data.duplicate) block.appendChild(makeRate(false));
                  if (btn.marker === 'correct' && data.hiddenDuplicate) block.appendChild(makeRate(true));
                }}
                content.appendChild(block);
              }}
            }});
        }}

        document.querySelectorAll('[data-test-role="game-group-tabs__item"]').forEach(tab => {{
          tab.addEventListener('click', () => renderTab(tab.textContent.trim(), true));
        }});
        setTimeout(() => renderTab('Hlavné', false), {int(cfg['hydration_delay_ms'])});
        </script>
        """
        body = (
            f'<div class="ticket-main-wrapper">{foreign_row}{empty_msg}</div>'
            '<div class="event-detail-page">'
            f'<div class="event-detail-title">{_html.escape(cfg["event_name"])}</div>'
            f'<div>{_html.escape(start_str)}</div>'
            f'<div>Futbal - {_html.escape(cfg["competition"])}</div>'
            '<div class="event-detail-tabs">'
            '<div data-test-role="game-group-tabs__item" class="active-tab">Hlavné</div>'
            '<div data-test-role="game-group-tabs__item">Handicap</div>'
            '<div data-test-role="game-group-tabs__item">Góly</div>'
            '<div data-test-role="game-group-tabs__item">Body</div>'
            '</div>'
            '<div class="event-detail-content"></div>'
            '</div>' + cookie_html + script
        )
        return 200, 'text/html; charset=utf-8', wrap_html('Tipos Mock', body), {}

    # ---------------- Synottip ----------------
    def _synottip(self, path: str, qs: dict[str, list[str]], cfg: dict[str, Any]):
        if path == '/api/match':
            teams = cfg['event_name'].replace(' – ', ' - ').split(' - ')
            return 200, 'application/json', json.dumps(dict(
                teams=teams,
                price=cfg['price'],
                disabled=cfg['disabled'],
                duplicate=cfg['duplicate_row'],
                slipPriceOverride=cfg['slip_price_override'],
                eventName=cfg['event_name'],
            )), {}

        start_str = format_tipos_start(cfg['start'])
        # Realistic two-step Cookiebot (Customize -> uncheck 3 toggles -> Decline)
        cookie_html = (
            '<div id="CybotCookiebotDialog" class="cookie-veil"><div class="cookie-box">'
            '<button type="button" id="CybotCookiebotDialogBodyLevelButtonCustomize" '
            'onclick="document.getElementById(\'cb-details\').style.display=\'block\';'
            'document.getElementById(\'CybotCookiebotDialogBodyButtonDecline\').style.display=\'inline-flex\'">'
            'Nastavenia</button>'
            '<div id="cb-details" style="display:none">'
            '<label><input type="checkbox" id="CybotCookiebotDialogBodyLevelButtonPreferencesInline" checked> Pref</label>'
            '<label><input type="checkbox" id="CybotCookiebotDialogBodyLevelButtonStatisticsInline" checked> Stat</label>'
            '<label><input type="checkbox" id="CybotCookiebotDialogBodyLevelButtonMarketingInline" checked> Mkt</label>'
            '</div>'
            '<button type="button" id="CybotCookiebotDialogBodyButtonDecline" style="display:none" '
            'onclick="document.getElementById(\'CybotCookiebotDialog\').remove()">Odmietnuť</button>'
            '</div></div>'
        ) if cfg['cookie_banner'] else ''
        foreign_sels = '[{id: 1}]' if cfg['foreign_slip'] else '[]'
        empty_msg = '' if cfg['foreign_slip'] else '<div>Váš tiket neobsahuje žiadne tipy.</div>'
        foreign_row = (
            '<div data-test-role="tips__item"><div class="event-name">Other - Event</div>'
            '<div class="game-name"><span>Zápas</span><span>Tip: Other</span></div>'
            '<div class="tip-rate">2,00</div></div>'
        ) if cfg['foreign_slip'] else ''

        script = f"""
        <script>
        const slipEl = document.querySelector('.ticket-main-wrapper');
        const ticketWrapper = {{
          tickets: [{{isLoggedUser: false, isOTBSettingSet: false, selections: {foreign_sels}}}],
          activeTicketIndex: 0
        }};
        slipEl.__reactFiber$syn = {{memoizedProps: {{ticketWrapper}}}};

        setTimeout(() => {{
          fetch('/api/match').then(r => r.json()).then(data => {{
            const content = document.querySelector('.event-detail-content');
            const makeSection = () => {{
              const block = document.createElement('div');
              const hdr = document.createElement('div');
              hdr.className = 'game-label-wrapper';
              hdr.textContent = 'Zápas';
              block.appendChild(hdr);
              const items = [
                {{name: data.teams[0], price: data.price, field: 'odd1', sel: '1', marker: 'correct', suspended: data.disabled}},
                {{name: 'Remíza', price: 3.20, field: 'oddX', sel: '2', marker: 'other', suspended: false}},
                {{name: data.teams[1], price: 3.40, field: 'odd2', sel: '3', marker: 'other', suspended: false}},
              ];
              for (const item of items) {{
                const key = '666-0-19d888-888_' + item.sel;
                const div = document.createElement('div');
                div.className = 'rate-btn' + (item.suspended ? ' disabled' : ' selectable');
                div.setAttribute('data-test-role', 'rate');
                div.dataset.harnessPrice = item.marker;
                const comma = item.price.toFixed(2).replace('.', ',');
                div.innerHTML = '<div>' + item.name + '</div><div>' + comma + '</div>';
                const mp = {{oddKey: key}};
                mp[item.field] = {{key: key, isSuspended: item.suspended, name: item.name}};
                div.__reactFiber$syn = {{memoizedProps: mp}};
                div.addEventListener('click', () => {{
                  if (item.suspended) return;
                  ticketWrapper.tickets[0].selections = [{{key}}];
                  const slipComma = (data.slipPriceOverride || item.price).toFixed(2).replace('.', ',');
                  slipEl.innerHTML =
                    '<div data-test-role="tips__item">' +
                      '<div class="event-name">' + data.eventName + '</div>' +
                      '<div class="game-name"><span class="blk">Zápas</span>' +
                        '<span class="blk">Tip: ' + item.name + '</span></div>' +
                      '<div class="tip-rate" id="syn-slip-odds">' + slipComma + '</div>' +
                    '</div>' +
                    '<input type="text" data-test-role="summary__total-stake" value="10">';
                }});
                block.appendChild(div);
              }}
              return block;
            }};
            content.appendChild(makeSection());
            if (data.duplicate) content.appendChild(makeSection());
          }});
        }}, {int(cfg['hydration_delay_ms'])});
        </script>
        """
        body = (
            f'<div class="ticket-main-wrapper">{foreign_row}{empty_msg}</div>'
            '<div class="event-detail-page">'
            f'<div class="event-detail-title">{_html.escape(cfg["event_name"])}</div>'
            f'<div>{_html.escape(start_str)}</div>'
            f'<div>Futbal - {_html.escape(cfg["competition"])}</div>'
            '<div class="event-detail-content"></div>'
            '</div>' + cookie_html + script
        )
        return 200, 'text/html; charset=utf-8', wrap_html('Synottip Mock', body), {}

    # ---------------- TipsportSK ----------------
    def _tipsport(self, path: str, qs: dict[str, list[str]], cfg: dict[str, Any]):
        if path == '/rest/search':
            q = (qs.get('q') or [''])[0]
            mode = cfg['tipsport_modal_mode']
            ev = cfg['event_name']
            is_cba = cfg['market'] == 'cba' or mode == 'cba_modal'
            fid = '9123456' if is_cba else '8424987'
            slug = 'basketbal-liaoning-flying-leopards-beijing-ducks' if is_cba else 'alpha-beta'
            href = f'https://www.tipsport.sk/kurzy/zapas/{slug}/{fid}/co-sa-tipuje'
            league = 'Čínska liga' if is_cba else cfg['competition']
            subtitle = cfg['tipsport_subtitle_override'] or format_tipsport_subtitle(cfg['start'], league)

            items = []
            if mode == 'empty':
                items = []
            elif mode == 'u21_only':
                wrong_href = f'https://www.tipsport.sk/kurzy/zapas/{slug}/9999999/co-sa-tipuje'
                items = [dict(title=f'{ev} U21', subtitle=subtitle, href=wrong_href, html=None)]
            elif mode == 'u21_then_exact':
                if q == ev:
                    items = [dict(title=ev, subtitle=subtitle, href=href, html=None)]
                else:
                    wrong_href = f'https://www.tipsport.sk/kurzy/zapas/{slug}/9999999/co-sa-tipuje'
                    items = [dict(title=f'{ev} U21', subtitle=subtitle, href=wrong_href, html=None)]
            elif mode == 'ambiguous_dup':
                items = [
                    dict(title=ev, subtitle=subtitle, href=href, html=None),
                    dict(title=ev, subtitle=subtitle, href=href, html=None),
                ]
            elif mode == 'highlighted':
                home, away = ev.replace(' – ', ' - ').split(' - ')
                items = [dict(
                    title=ev, subtitle=subtitle, href=href,
                    html=f'<span>{_html.escape(home)}</span>\n<span> - </span>\n<span>{_html.escape(away)}</span>',
                )]
            else:
                # 'standard' or 'cba_modal'
                items = [dict(title=ev, subtitle=subtitle, href=href, html=None)]

            return 200, 'application/json', json.dumps(dict(
                header=f'Udalosti ({len(items)})',
                items=items,
                mode=mode,
            )), {}

        if path == '/api/event':
            is_cba = cfg['market'] == 'cba'
            is_dc = cfg['market'] == 'double_chance'
            fid = '9123456' if is_cba else '8424987'
            mid = '2399111' if is_cba else '111'
            sid = '2899222' if is_cba else ('224' if is_dc else '222')
            heading = (
                'Víťaz zápasu do rozhodnutia' if is_cba else
                'Výsledok zápasu'
            )
            slip_title = (
                'Víťaz zápasu do rozhodnutia' if is_cba else
                ('Výsledok zápasu - Dvojtip' if is_dc else 'Výsledok zápasu')
            )
            home = cfg['event_name'].replace(' – ', ' - ').split(' - ')[0]
            label = home if is_cba else (f'Neprehra {home}' if is_dc else home)
            return 200, 'application/json', json.dumps(dict(
                fid=fid, mid=mid, sid=sid, heading=heading, slipTitle=slip_title,
                label=label, eventName=cfg['event_name'], price=cfg['price'],
                disabled=cfg['disabled'], duplicate=cfg['duplicate_row'],
                foreignSlip=cfg['foreign_slip'], slipPriceOverride=cfg['slip_price_override'],
            )), {}

        if path.endswith('/co-sa-tipuje'):
            img_html = '<img src="https://www.tipsport.sk/imgproxy/promo.jpg" alt="">' if cfg['imgproxy_403'] else ''
            script = f"""
            <script>
            setTimeout(() => {{
              fetch('/api/event').then(r => r.json()).then(d => {{
                const slip = document.getElementById('tp-slip');
                const host = document.getElementById('tp-host');
                if (d.foreignSlip) {{
                  slip.innerHTML = '<div data-atid="oppRow||' + d.sid + '||' + d.mid + '||1.80||' + d.fid + '">cudzí tip</div>';
                }} else {{
                  slip.textContent = 'Tiket je prázdny.';
                }}
                const makeBtn = () => {{
                  const b = document.createElement('button');
                  b.type = 'button';
                  b.dataset.id = d.sid;
                  b.dataset.eventId = d.mid;
                  b.dataset.harnessPrice = 'correct';
                  b.dataset.atid = 'content||ODD||' + d.sid + '||' + d.mid + '||' + d.price.toFixed(2) + '||' + d.fid;
                  if (d.disabled) b.setAttribute('aria-disabled', 'true');
                  b.innerHTML = '<span class="blk">' + d.label + '</span><span class="blk">' + d.price.toFixed(2) + '</span>';
                  b.addEventListener('click', () => {{
                    if (b.getAttribute('aria-disabled') === 'true') return;
                    const shown = (d.slipPriceOverride || d.price).toFixed(2);
                    slip.innerHTML =
                      '<div data-atid="oppRow||' + d.sid + '||' + d.mid + '||' + shown + '||' + d.fid + '" id="tp-slip-row">' +
                        '<div>' + d.eventName + '</div>' +
                        '<div>' + d.slipTitle + ': ' + d.label + '</div>' +
                        '<div id="tp-slip-odds">' + shown + '</div>' +
                      '</div>' +
                      '<input type="text" data-atid="txtAmountPaid" value="10">';
                  }});
                  return b;
                }};
                const wrap = document.createElement('div');
                wrap.innerHTML = '<div>' + d.heading + '</div><div><div><div><div class="slot"></div></div></div></div>';
                const slot = wrap.querySelector('.slot');
                slot.appendChild(makeBtn());
                if (d.duplicate) slot.appendChild(makeBtn());
                host.appendChild(wrap);
              }});
            }}, {int(cfg['hydration_delay_ms'])});
            </script>
            """
            body = f'<div>Prihlásiť</div>{img_html}<div id="tp-slip"></div><div id="tp-host"></div>' + script
            return 200, 'text/html; charset=utf-8', wrap_html('Tipsport Event Mock', body), {}

        # Tipsport homepage with search modal
        banners = (
            '<div id="tp-cookie" class="cookie-veil"><div class="cookie-box">'
            '<button type="button" onclick="document.getElementById(\'tp-cookie\').remove()">Odmietnuť všetko</button>'
            '</div></div>'
            '<div id="tp-promo"><button type="button" onclick="this.parentElement.remove()">NEMÁM ZÁUJEM</button></div>'
        ) if cfg['cookie_banner'] else ''
        img_html = '<img src="https://www.tipsport.sk/imgproxy/promo.jpg" alt="">' if cfg['imgproxy_403'] else ''
        script = f"""
        <script>
        const btn = document.getElementById('open-search');
        const modal = document.getElementById('search-modal');
        const input = document.getElementById('search-input');
        const results = document.getElementById('search-results');
        btn.addEventListener('click', () => {{ modal.style.display = 'block'; input.focus(); }});
        let timer = null;
        input.addEventListener('input', () => {{
          clearTimeout(timer);
          const q = input.value;
          timer = setTimeout(() => {{
            fetch('/rest/search?q=' + encodeURIComponent(q)).then(r => r.json()).then(data => {{
              results.innerHTML = '';
              const h = document.createElement('div');
              h.className = 'SearchModal-sectionHeader';
              h.textContent = data.header;
              results.appendChild(h);
              for (const item of data.items) {{
                const row = document.createElement('div');
                row.className = data.mode === 'cba_modal'
                  ? 'EventSearchModal-row'
                  : 'SearchSuggestions-styled__SuggestionItem-sc1';
                const a = document.createElement('a');
                a.href = item.href;
                const titleDiv = document.createElement('div');
                titleDiv.className = data.mode === 'cba_modal'
                  ? 'EventSearchModal-title'
                  : 'SearchSuggestions-styled__Title';
                if (item.html) titleDiv.innerHTML = item.html;
                else titleDiv.textContent = item.title;
                const metaDiv = document.createElement('div');
                metaDiv.className = data.mode === 'cba_modal'
                  ? 'EventSearchModal-meta'
                  : 'SearchSuggestions-styled__Meta';
                metaDiv.textContent = item.subtitle;
                a.appendChild(titleDiv);
                a.appendChild(metaDiv);
                row.appendChild(a);
                results.appendChild(row);
              }}
            }});
          }}, {int(cfg['hydration_delay_ms'])});
        }});
        </script>
        """
        body = (
            f'<div>Prihlásiť</div>{banners}{img_html}'
            '<button type="button" id="open-search">Hľadať</button>'
            '<div id="search-modal" role="dialog" style="display:none;border:1px solid #94a3b8;padding:12px">'
            '<input id="search-input" type="text" placeholder="Hľadať v ponuke">'
            '<div id="search-results"></div></div>' + script
        )
        return 200, 'text/html; charset=utf-8', wrap_html('Tipsport Home Mock', body), {}

    # ---------------- Stake ----------------
    def _stake(self, path: str, qs: dict[str, list[str]], cfg: dict[str, Any]):
        market = cfg['market']
        sport_slug = 'ice-hockey' if market in ('totals', 'odd_even') else 'soccer'
        sport_title = 'Ice Hockey' if sport_slug == 'ice-hockey' else 'Soccer'
        ev_path = f'/sports/{sport_slug}/england/premier-league/{cfg["start"] * 1000}-alpha-beta'
        ev_url = f'https://stake.com{ev_path}'

        if path == '/_api/search':
            teams = cfg['event_name'].replace(' – ', ' - ').split(' - ')
            return 200, 'application/json', json.dumps(dict(
                path=ev_path, eventName=cfg['event_name'], home=teams[0], away=teams[1],
            )), {}

        if path == '/_api/markets':
            price = cfg['price']
            if path == '/_api/markets' and (qs.get('tab') or ['main'])[0] == 'all':
                m = dict(header='Odd/Even (Incl. Overtime and Penalties)', half=False, buttons=[
                    dict(aria='Odd', display='Odd', price=price, marker='correct', disabled=cfg['disabled']),
                    dict(aria='Even', display='Even', price=1.90, marker='other', disabled=False),
                ])
            elif (qs.get('tab') or ['main'])[0] == 'half':
                m = dict(header='Half - Both Teams to Score', half=True, buttons=[
                    dict(aria='Yes', display='Yes', price=price, marker='correct', disabled=cfg['disabled']),
                    dict(aria='No', display='No', price=1.85, marker='other', disabled=False),
                ])
            elif market == 'totals':
                m = dict(header='Total (Incl. Overtime and Penalties)', half=False, isTotal=True, buttons=[
                    dict(aria='Over 2.5', display='2.5', price=price, marker='correct', disabled=cfg['disabled']),
                    dict(aria='Over 3.0', display='3.0', price=2.60, marker='wrong-line', disabled=False),
                    dict(aria='Under 2.5', display='2.5', price=1.80, marker='other', disabled=False),
                ])
            else:
                m = dict(header='1x2', half=False, buttons=[
                    dict(aria='Alpha', display='Alpha', price=price, marker='correct', disabled=cfg['disabled']),
                    dict(aria='Draw', display='Draw', price=3.20, marker='other', disabled=False),
                    dict(aria='Beta', display='Beta', price=3.40, marker='other', disabled=False),
                ])
            return 200, 'application/json', json.dumps(dict(
                market=m,
                duplicate=cfg['duplicate_row'],
                foreignSlip=cfg['foreign_slip'],
                slipPriceOverride=cfg['slip_price_override'],
                eventName=cfg['stake_sponsor_slip_name'] or cfg['event_name'],
                eventUrl=ev_url,
                marketName=(
                    '2nd Half - Both Teams to Score' if market == 'half_btts' else
                    'Odd/Even (Incl. Overtime and Penalties)' if market == 'odd_even' else
                    'Total (Incl. Overtime and Penalties)' if market == 'totals' else '1x2'
                ),
            )), {}

        if path.startswith('/sports/'):
            tab = 'all' if path.endswith('/markets/all') else ('half' if path.endswith('/markets/1st2ndhalfmarkets') else 'main')
            script = f"""
            <script>
            const TAB = {json.dumps(tab)};
            const EV_PATH = {json.dumps(ev_path)};
            let activeHalf = '1st Half';

            function loadMarket(tabName) {{
              fetch('/_api/markets?tab=' + encodeURIComponent(tabName)).then(r => r.json()).then(data => {{
                const slipHost = document.getElementById('stake-slip-host');
                const mobileSlip = document.getElementById('mobile-slip');
                if (data.foreignSlip) {{
                  mobileSlip.textContent = '1';
                  slipHost.innerHTML = '<span data-testid="neo-betslip-count">1</span><div data-testid="betslip-odds-payout">1.90</div>';
                }}
                const host = document.getElementById('stake-markets');
                host.innerHTML = '';
                const m = data.market;
                const outer = document.createElement('div');
                const head = document.createElement('div');
                head.textContent = m.header;
                outer.appendChild(head);

                const l1 = document.createElement('div');
                const l2 = document.createElement('div');
                const l3 = document.createElement('div');
                const l4 = document.createElement('div');
                if (m.half) {{
                  const toggleWrap = document.createElement('div');
                  for (const hName of ['1st Half', '2nd Half']) {{
                    const hb = document.createElement('button');
                    hb.type = 'button';
                    hb.textContent = hName;
                    hb.setAttribute('aria-pressed', hName === activeHalf ? 'true' : 'false');
                    hb.addEventListener('click', () => {{
                      activeHalf = hName;
                      toggleWrap.querySelectorAll('button').forEach(x =>
                        x.setAttribute('aria-pressed', x.textContent === activeHalf ? 'true' : 'false'));
                    }});
                    toggleWrap.appendChild(hb);
                  }}
                  l2.appendChild(toggleWrap);
                }}
                const makeBtn = (btn) => {{
                  const b = document.createElement('button');
                  b.type = 'button';
                  b.setAttribute('data-testid', 'fixture-outcome');
                  b.setAttribute('aria-label', btn.aria);
                  b.dataset.harnessPrice = btn.marker;
                  if (btn.disabled) b.setAttribute('aria-disabled', 'true');
                  b.innerHTML = '<span class="blk">' + btn.display + '</span><span class="blk">' + btn.price.toFixed(2) + '</span>';
                  b.addEventListener('click', () => {{
                    if (b.getAttribute('aria-disabled') === 'true') return;
                    const shown = (data.slipPriceOverride || btn.price).toFixed(2);
                    mobileSlip.textContent = '1';
                    slipHost.innerHTML =
                      '<span data-testid="neo-betslip-count">1</span>' +
                      '<div><div><div><div><div>' +
                        '<a href="' + data.eventUrl + '">' + data.eventName + '</a>' +
                        '<div>' + btn.aria + '</div>' +
                        '<div>' + data.marketName + '</div>' +
                        '<div data-testid="betslip-odds-payout" id="stake-slip-odds">' + shown + '</div>' +
                      '</div></div></div></div></div>' +
                      '<input type="number" aria-label="Stake" value="10">';
                  }});
                  return b;
                }};
                const targetWrap = m.isTotal ? l4 : l3;
                for (const btn of m.buttons) {{
                  targetWrap.appendChild(makeBtn(btn));
                  if (btn.marker === 'correct' && data.duplicate) targetWrap.appendChild(makeBtn(btn));
                }}
                if (m.isTotal) {{ l3.appendChild(l4); }}
                l2.appendChild(l3);
                l1.appendChild(l2);
                outer.appendChild(l1);
                host.appendChild(outer);
              }});
            }}

            document.getElementById('tab-all').addEventListener('click', () => {{
              history.pushState({{}}, '', EV_PATH + '/markets/all');
              loadMarket('all');
            }});
            document.getElementById('tab-half').addEventListener('click', () => {{
              history.pushState({{}}, '', EV_PATH + '/markets/1st2ndhalfmarkets');
              loadMarket('half');
            }});
            setTimeout(() => loadMarket(TAB), {int(cfg['hydration_delay_ms'])});
            </script>
            """
            body = (
                f'<div>Sign In</div><div>{sport_title}: {_html.escape(cfg["event_name"])} | Sports Betting</div>'
                '<div id="mobile-slip" data-testid="neo-mobile-betslip" aria-label="Bet Slip"></div>'
                '<div id="stake-slip-host"></div>'
                '<div class="tabs">'
                '<button type="button" id="tab-all" data-testid="tab-all">All</button>'
                '<button type="button" id="tab-half" data-testid="tab-1st2ndhalfmarkets">1st/2nd Half</button>'
                '</div>'
                '<div id="stake-markets"></div>' + script
            )
            return 200, 'text/html; charset=utf-8', wrap_html('Stake Event Mock', body), {}

        # Stake homepage (Meta+k -> Sportsbook -> search input -> event link)
        script = f"""
        <script>
        const modal = document.getElementById('stake-search-modal');
        const input = document.getElementById('stake-search-input');
        const results = document.getElementById('stake-search-results');
        let inSports = false;
        window.addEventListener('keydown', e => {{
          if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {{
            e.preventDefault();
            modal.style.display = 'block';
          }}
        }});
        document.getElementById('stake-sports-tab').addEventListener('click', () => {{
          inSports = true;
          input.focus();
        }});
        input.addEventListener('input', () => {{
          if (!inSports) return;
          setTimeout(() => {{
            fetch('/_api/search?q=' + encodeURIComponent(input.value)).then(r => r.json()).then(d => {{
              results.innerHTML =
                '<a href="' + d.path + '">' + d.eventName + '</a>' +
                '<a href="' + d.path + '">' + d.home + '</a>' +
                '<a href="' + d.path + '">' + d.away + '</a>';
            }});
          }}, {int(cfg['hydration_delay_ms'])});
        }});
        </script>
        """
        body = (
            '<div>Sign In</div>'
            '<input id="stake-search-input" data-testid="search" placeholder="Search">'
            '<div id="stake-search-modal" style="display:none">'
            '<button type="button" id="stake-sports-tab">Sportsbook</button>'
            '<div id="stake-search-results"></div></div>' + script
        )
        return 200, 'text/html; charset=utf-8', wrap_html('Stake Home Mock', body), {}


class MockInspectorServer:
    """Local ThreadingHTTPServer on 127.0.0.1:0 mocking Inspector /api/arb* endpoints."""

    def __init__(self):
        self._lock = threading.Lock()
        self.arb_state: dict[str, Any] = {}
        self.revalidate_result: dict[str, Any] = {}
        self.leg_responses: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self.requests: list[dict[str, Any]] = []

        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def _reply(self, status: int, data: dict[str, Any]):
                body = json.dumps(data).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                parsed = urlsplit(self.path)
                with owner._lock:
                    owner.requests.append({'method': 'GET', 'path': self.path})
                    if parsed.path == '/api/arb':
                        data = owner.arb_state
                    elif parsed.path == '/api/arb/leg':
                        qs = parse_qs(parsed.query)
                        key = tuple((qs.get(k) or [''])[0] for k in ('bookmaker', 'fixture', 'market_id', 'selection_id'))
                        data = owner.leg_responses.get(key)
                        if data is None:
                            self._reply(404, {'error': 'not_found'})
                            return
                    else:
                        self._reply(404, {'error': 'not_found'})
                        return
                self._reply(200, data)

            def do_POST(self):
                parsed = urlsplit(self.path)
                size = int(self.headers.get('Content-Length') or '0')
                raw = self.rfile.read(size) if size > 0 else b'{}'
                payload = json.loads(raw.decode('utf-8'))
                with owner._lock:
                    owner.requests.append({'method': 'POST', 'path': self.path, 'body': payload})
                    if parsed.path == '/api/arb/revalidate':
                        data = owner.revalidate_result
                    else:
                        self._reply(404, {'error': 'not_found'})
                        return
                self._reply(200, data)

        self._server = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={'poll_interval': 0.05},
            daemon=True,
            name='mock-inspector',
        )
        self._thread.start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def register_leg(self, leg: dict[str, Any]):
        key = (leg['bookmaker'], leg['fixture'], leg['market_id'], leg['selection_id'])
        row = dict(leg, event_url=leg['deep_link']['event_url'])
        with self._lock:
            self.leg_responses[key] = row

    def set_arb(self, state: dict[str, Any], revalidate_result: dict[str, Any] | None = None):
        with self._lock:
            self.arb_state = state
            if revalidate_result is not None:
                self.revalidate_result = revalidate_result


class MockBookmakerCluster:
    """Owns 6 independent local 127.0.0.1:0 bookmaker HTTP servers + Fortuna API probe server."""

    def __init__(self):
        self.servers: dict[str, _BookmakerServer] = {
            book: _BookmakerServer(book, host)
            for book, host in BOOKMAKER_HOSTS.items()
        }
        self._fortuna_api = _BookmakerServer('FortunaAPI', 'api.ifortuna.sk')
        self.host_ports: dict[str, int] = {
            host: self.servers[book].port for book, host in BOOKMAKER_HOSTS.items()
        }
        self.host_ports['api.ifortuna.sk'] = self._fortuna_api.port

    def server(self, book: str) -> _BookmakerServer:
        return self.servers[book]

    def reset_all(self):
        for srv in self.servers.values():
            srv.reset()
        self._fortuna_api.reset()

    def close(self):
        for srv in self.servers.values():
            srv.close()
        self._fortuna_api.close()


class OfflineRouteBridge:
    """Reject-all Playwright route handler bridging ONLY allowlisted hosts to 127.0.0.1:<port>."""

    def __init__(self, cluster: MockBookmakerCluster):
        self.cluster = cluster
        self._lock = threading.Lock()
        self.fulfilled: list[tuple[str, int, int]] = []  # (url, local_port, status)
        self.aborted: list[str] = []
        self.continued_count = 0

    def reset_logs(self):
        with self._lock:
            self.fulfilled.clear()
            self.aborted.clear()
            self.continued_count = 0

    def attach(self, context):
        context.route('**/*', self._handle)

    def _handle(self, route):
        req = route.request
        parsed = urlsplit(req.url)
        host = parsed.hostname or ''
        local_port = self.cluster.host_ports.get(host)
        if local_port is None:
            with self._lock:
                self.aborted.append(req.url)
            route.abort('blockedbyclient')
            return

        path = parsed.path or '/'
        if parsed.query:
            path += '?' + parsed.query

        conn = http.client.HTTPConnection('127.0.0.1', local_port, timeout=5)
        try:
            body = req.post_data_buffer if req.post_data else None
            headers = {'Host': host, 'X-Mock-Original-Url': req.url}
            if body is not None:
                headers['Content-Type'] = req.headers.get('content-type', 'application/json')
            conn.request(req.method, path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            resp_headers = {k: v for k, v in resp.getheaders()
                            if k.lower() not in ('transfer-encoding', 'connection')}
            status = resp.status
        finally:
            conn.close()

        with self._lock:
            self.fulfilled.append((req.url, local_port, status))
        route.fulfill(status=status, headers=resp_headers, body=raw)


# ---------------------------------------------------------------------------
# CDP Closed-Shadow-DOM HUD inspector & real user interaction driver
# ---------------------------------------------------------------------------

class ClosedShadowHudInspector:
    """Inspects and interacts with prefill_hud.js's closed Shadow DOM via CDP + real input."""

    def __init__(self, page):
        self.page = page
        self.cdp = page.context.new_cdp_session(page)

    def close(self):
        try:
            self.cdp.detach()
        except Exception:
            pass

    def _hud_shadow_root(self) -> dict[str, Any] | None:
        doc = self.cdp.send('DOM.getDocument', {'depth': -1, 'pierce': True})
        def walk(node):
            if node.get('nodeName') == 'ASIDE' and node.get('shadowRoots'):
                return node['shadowRoots'][0]
            for key in ('children', 'shadowRoots'):
                for child in node.get(key) or ():
                    found = walk(child)
                    if found is not None:
                        return found
            return None
        return walk(doc['root'])

    def _find_nodes(self, predicate) -> list[dict[str, Any]]:
        sr = self._hud_shadow_root()
        if sr is None:
            return []
        out = []
        def walk(node):
            if predicate(node):
                out.append(node)
            for child in node.get('children') or ():
                walk(child)
        walk(sr)
        return out

    def _call_on_node(self, backend_node_id: int, fn_decl: str, *args):
        obj = self.cdp.send('DOM.resolveNode', {'backendNodeId': backend_node_id})['object']
        res = self.cdp.send('Runtime.callFunctionOn', {
            'objectId': obj['objectId'],
            'functionDeclaration': fn_decl,
            'arguments': [{'value': a} for a in args],
            'returnByValue': True,
        })
        if 'exceptionDetails' in res:
            raise RuntimeError(f'CDP call failed: {res["exceptionDetails"]}')
        return res['result'].get('value')

    def is_mounted(self) -> bool:
        return self._hud_shadow_root() is not None

    def read_state(self) -> dict[str, Any]:
        """Read full visible HUD & R16 calculator state from the closed shadow root."""
        sections = self._find_nodes(lambda n: n.get('nodeName') == 'SECTION')
        if not sections:
            return {'mounted': False}
        panel_id = sections[0]['backendNodeId']
        return self._call_on_node(panel_id, """
        function() {
          const header = this.querySelector('header');
          const title = header ? header.querySelector('b')?.textContent : '';
          const headerBtns = header ? [...header.querySelectorAll('button')].map(b => b.textContent) : [];
          const body = this.children[1];
          const quote = body ? body.children[2] : null;
          const stake = body ? body.children[3] : null;
          const calc = body ? body.querySelector('section[aria-label="Kontrola stávok — dve nohy"]') : null;
          const stornoLines = body
            ? [...body.children]
                .filter(el => el.tagName === 'DIV' && el !== quote && el.textContent.includes(' · '))
                .map(el => el.textContent)
            : [];
          let calcState = null;
          if (calc) {
            const sel = calc.querySelector('select');
            const stakeInputs = [...calc.querySelectorAll('label input')];
            const priceInputs = [...calc.querySelectorAll('input[aria-label^="Kurz"]')];
            const resultBox = calc.querySelectorAll(':scope > div');
            const res = resultBox[resultBox.length - 1];
            const resChildren = res ? [...res.children] : [];
            calcState = {
              mode: sel ? sel.value : null,
              stakes: stakeInputs.map(i => i.value),
              prices: priceInputs.map(i => i.value),
              notes: [...calc.querySelectorAll('label[for]')].map(l => l.nextElementSibling?.textContent || ''),
              worstText: resChildren[0]?.textContent || '',
              netsText: resChildren[1]?.textContent || '',
              verdictText: resChildren[2]?.textContent || '',
              verdictColor: resChildren[2]?.style?.color || '',
              limitsText: resChildren[3]?.textContent || '',
              fullText: calc.textContent,
            };
          }
          const recordBtn = body ? [...body.querySelectorAll('button')].find(b => b.textContent.includes('BetTrackeri')) : null;
          return {
            mounted: true,
            title,
            headerBtns,
            bodyHidden: body ? Boolean(body.hidden) : false,
            quoteText: quote ? quote.textContent : '',
            quoteBg: quote ? quote.style.background : '',
            quoteColor: quote ? quote.style.color : '',
            stakeText: stake ? stake.textContent : '',
            stornoLines,
            hasRecordBtn: Boolean(recordBtn),
            fullText: this.textContent,
            calc: calcState,
          };
        }
        """)

    def _center_of(self, backend_node_id: int) -> tuple[float, float]:
        self._call_on_node(backend_node_id, 'function(){ this.scrollIntoView({block:"center", behavior:"instant"}); }')
        box = self.cdp.send('DOM.getBoxModel', {'backendNodeId': backend_node_id})['model']['content']
        xs = box[0::2]
        ys = box[1::2]
        return (min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0

    def _click_node(self, backend_node_id: int):
        cx, cy = self._center_of(backend_node_id)
        self.page.mouse.click(cx, cy)

    def _calc_stake_inputs(self) -> list[dict[str, Any]]:
        inputs = self._find_nodes(lambda n: n.get('nodeName') == 'INPUT')
        stake_nodes = []
        for node in inputs:
            aria = self._call_on_node(node['backendNodeId'], 'function(){ return this.getAttribute("aria-label") || ""; }')
            if not aria.startswith('Kurz'):
                stake_nodes.append(node)
        return stake_nodes

    def _calc_price_inputs(self) -> list[dict[str, Any]]:
        inputs = self._find_nodes(lambda n: n.get('nodeName') == 'INPUT')
        price_nodes = []
        for node in inputs:
            aria = self._call_on_node(node['backendNodeId'], 'function(){ return this.getAttribute("aria-label") || ""; }')
            if aria.startswith('Kurz'):
                price_nodes.append(node)
        return price_nodes

    def set_accepted_mode(self, mode_value: str):
        selects = self._find_nodes(lambda n: n.get('nodeName') == 'SELECT')
        assert len(selects) == 1, f'Expected 1 select in HUD calculator, found {len(selects)}'
        self._call_on_node(
            selects[0]['backendNodeId'],
            "function(v){ this.value = v; this.dispatchEvent(new Event('change', {bubbles:true})); }",
            mode_value,
        )

    def type_stake(self, leg_idx: int, value: str):
        stake_nodes = self._calc_stake_inputs()
        node = stake_nodes[leg_idx]
        self._click_node(node['backendNodeId'])
        # Clear cleanly across macOS / Linux via focus + select + Backspace, then type real keys
        self._call_on_node(node['backendNodeId'], 'function(){ this.focus(); this.select(); }')
        self.page.keyboard.press('Backspace')
        self.page.keyboard.type(value)

    def type_price(self, leg_idx: int, value: str):
        price_nodes = self._calc_price_inputs()
        node = price_nodes[leg_idx]
        self._click_node(node['backendNodeId'])
        self._call_on_node(node['backendNodeId'], 'function(){ this.focus(); this.select(); }')
        self.page.keyboard.press('Backspace')
        self.page.keyboard.type(value)

    def scroll_to_top(self):
        sections = self._find_nodes(lambda n: n.get('nodeName') == 'SECTION')
        if sections:
            self._call_on_node(sections[0]['backendNodeId'], 'function(){ this.scrollTop = 0; }')

    def click_toggle(self):
        buttons = self._find_nodes(lambda n: n.get('nodeName') == 'BUTTON')
        for b in buttons:
            txt = self._call_on_node(b['backendNodeId'], 'function(){ return this.textContent; }')
            if txt in ('Zbaliť', 'Rozbaliť'):
                self._click_node(b['backendNodeId'])
                return
        raise AssertionError('Toggle button not found in HUD')

    def click_close(self):
        buttons = self._find_nodes(lambda n: n.get('nodeName') == 'BUTTON')
        for b in buttons:
            aria = self._call_on_node(b['backendNodeId'], 'function(){ return this.getAttribute("aria-label") || ""; }')
            if aria == 'Zavrieť kontrolu':
                self._click_node(b['backendNodeId'])
                return
        raise AssertionError('Close button not found in HUD')

    def click_record(self, *, trusted: bool = True):
        buttons = self._find_nodes(lambda n: n.get('nodeName') == 'BUTTON')
        for b in buttons:
            txt = self._call_on_node(b['backendNodeId'], 'function(){ return this.textContent; }')
            if 'BetTrackeri' in txt:
                if trusted:
                    self._click_node(b['backendNodeId'])
                else:
                    self._call_on_node(b['backendNodeId'], 'function(){ this.click(); }')
                return
        raise AssertionError('Record button not found in HUD')
