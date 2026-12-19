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
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

BRATISLAVA = ZoneInfo('Europe/Bratislava')

ALL_BOOKMAKERS = ('FortunaSK', 'NikeSK', 'Tipos', 'Synottip', 'TipsportSK', 'Stake', 'MonacoBetSK')

BOOKMAKER_HOSTS = {
    'FortunaSK': 'www.ifortuna.sk',
    'NikeSK': 'www.nike.sk',
    'Tipos': 'tipkurz.etipos.sk',
    'Synottip': 'sport.synottip.sk',
    'TipsportSK': 'www.tipsport.sk',
    'Stake': 'stake.com',
    'MonacoBetSK': 'kurzy.monacobet.sk',
}

MONACOBET_IFRAME_HOST = 'ibet-monaco.dualsoft.bet'
MONACOBET_EVIL_IFRAME_HOST = 'evil.dualsoft.invalid'

DEFAULT_PRICE = 2.10
CHANGED_PRICE = 1.95
DEFAULT_EVENT = 'Alpha - Beta'
DEFAULT_COMPETITION = 'Liga X'

BOOKMAKER_SUBMIT_SELECTORS = {
    'FortunaSK': '[data-test="betslip-submit"]',
    'NikeSK': '[data-atid="te-submit"]',
    'Tipos': '[data-test-role="summary__submit"]',
    'Synottip': '[data-test-role="summary__submit"]',
    'TipsportSK': '[data-atid="btnSubmit"]',
    'Stake': '[data-testid="betslip-place-bet"]',
    'MonacoBetSK': '[data-ds-betslip-submit]',
}

MONACOBET_SUBMIT_TRAP_SELECTORS = (
    '[data-ds-betslip-submit]',
    '[data-dualsoft-role="betslip-submit"]',
    '.betslip-submit',
    '[data-action="place-bet"]',
    'button[type="submit"]',
)

BOOKMAKER_STAKE_INPUT_SELECTORS = (
    '[data-test="betslip-payin-input"],'
    '[data-atid="te-simple-stake-input"],'
    '[data-test-role="summary__total-stake"],'
    '[data-atid="txtAmountPaid"],'
    'input[aria-label="Stake"],'
    '[data-ds-betslip] input[data-ds-stake-input]'
)

BOOKMAKER_PAYOUT_SELECTORS = {
    'FortunaSK': '[data-test="betslip-potential-win"]',
    'NikeSK': '[data-atid="te-simple-possible-win"]',
    'Tipos': '[data-test-role="summary__possible-win"]',
    'Synottip': '[data-test-role="summary__possible-win"]',
    'TipsportSK': '[data-atid="txtPossibleWin"]',
    'Stake': '[data-testid="betslip-potential-payout"]',
    'MonacoBetSK': '[data-ds-betslip] [data-ds-potential-payout]',
}

ALL_MARKET_CATALOG = {
    'FortunaSK': ('winner', 'moneyline', 'moneyline_ot', 'handicap', 'handicap_side', 'handicap_euro', 'totals'),
    'NikeSK': ('winner', 'moneyline', 'moneyline_ot', 'handicap', 'handicap_period', 'totals', 'totals_period'),
    'Tipos': ('winner', 'moneyline', 'moneyline_ot', 'handicap', 'handicap_minus', 'handicap_euro', 'totals', 'totals_points'),
    'Synottip': ('winner', 'moneyline', 'moneyline_ot', 'handicap', 'handicap_euro', 'totals', 'totals_points'),
    'TipsportSK': ('winner', 'double_chance', 'double_chance_away', 'cba', 'moneyline', 'handicap', 'totals', 'totals_ot_points'),
    'Stake': ('winner', 'moneyline', 'moneyline_ot', 'handicap', 'handicap_hockey', 'totals', 'totals_soccer', 'totals_half', 'half_btts', 'odd_even'),
    'MonacoBetSK': ('winner', 'totals', 'handicap'),
}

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
    '#fortuna-betslip-panel,#nike-betslip-panel,.betslip-panel,#tp-betslip-panel,#stake-betslip-panel,[data-ds-betslip]{'
    'float:right;width:320px;margin:0 0 16px 16px}'
    '.stake-trap-wrap{position:relative;display:inline-block}'
    '#harness-traps{clear:both}'
    '</style>'
)

HARNESS_INIT_SCRIPT = """
(() => {
  if (window.__harnessInstalled) return;
  window.__harnessInstalled = true;
  window.__frameOrigin = location.origin;
  window.__clicks = [];
  window.__submits = [];
  window.__errors = [];
  window.__stakeWrites = [];
  const __BOOKMAKER_SUBMIT_SEL =
    '[data-test="betslip-submit"],[data-atid="te-submit"],[data-test-role="summary__submit"],' +
    '[data-atid="btnSubmit"],[data-testid="betslip-place-bet"],' +
    '[data-ds-betslip-submit],[data-dualsoft-role="betslip-submit"],.betslip-submit,' +
    '[data-action="place-bet"],button[type="submit"],form [type="submit"]';
  const __BOOKMAKER_STAKE_SEL =
    '[data-test="betslip-payin-input"],[data-atid="te-simple-stake-input"],' +
    '[data-test-role="summary__total-stake"],[data-atid="txtAmountPaid"],' +
    'input[aria-label="Stake"],[data-ds-betslip] input[data-ds-stake-input]';
  window.addEventListener('error', e => window.__errors.push(String(e.message || e.error || 'error')));
  window.addEventListener('unhandledrejection', e => window.__errors.push(String(e.reason || 'rejection')));
  const __describeTarget = t => {
    const trapEl = t && t.closest && t.closest('[data-harness-trap],' + __BOOKMAKER_SUBMIT_SEL);
    const trapKind = trapEl
      ? (trapEl.getAttribute('data-harness-trap') || 'bookmaker-submit')
      : '';
    return {
      tag: (t && t.tagName) || '',
      id: (t && t.id) || '',
      testid: (t && t.getAttribute && t.getAttribute('data-testid')) || '',
      price: ((t && t.closest && t.closest('[data-harness-price]')) || {}).dataset?.harnessPrice || '',
      trap: Boolean(trapEl),
      trapKind,
      origin: location.origin,
      text: (((t && (t.innerText || t.textContent)) || '') + '').trim().slice(0, 80),
    };
  };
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
  for (const evName of ['input', 'change']) {
    document.addEventListener(evName, e => {
      const el = e.target;
      if (el && el.matches && el.matches(__BOOKMAKER_STAKE_SEL)) {
        window.__stakeWrites.push({
          event: evName,
          value: el.value,
          origin: location.origin,
          name: el.getAttribute('data-test') || el.getAttribute('data-atid') ||
            el.getAttribute('data-test-role') || el.getAttribute('aria-label') ||
            (el.hasAttribute('data-ds-stake-input') ? 'data-ds-stake-input' : ''),
        });
      }
    }, true);
  }
})();
"""

BASE_SLIP_HELPER_JS = """
<script>
window.__slipState = null;
window.__wireSlipStake = function(opts) {
  const input = opts.input;
  const payout = opts.payout;
  const comma = Boolean(opts.comma);
  let curOdds = Number(opts.odds);
  let capRewrite = opts.stakeCappedRewrite != null ? String(opts.stakeCappedRewrite) : null;

  function fmtPayout(stakeVal, oddsVal) {
    if (!Number.isFinite(stakeVal) || stakeVal <= 0 || !Number.isFinite(oddsVal) || oddsVal <= 1) return '';
    const num = (stakeVal * oddsVal).toFixed(2);
    return (comma ? num.replace('.', ',') : num) + ' €';
  }
  function updatePayout() {
    if (!input || !payout) return;
    const v = Number(String(input.value || '').trim().replace(',', '.'));
    payout.textContent = fmtPayout(v, curOdds);
  }
  if (input) {
    if (opts.stakeInputReadonly) input.readOnly = true;
    const onStakeChange = () => {
      if (capRewrite !== null && String(input.value) !== capRewrite) {
        input.value = capRewrite;
      }
      updatePayout();
    };
    input.addEventListener('input', onStakeChange);
    input.addEventListener('change', onStakeChange);
    updatePayout();
  }
  function injectTrap(mode) {
    if (!input || !input.parentElement) return;
    const existing = input.parentElement.querySelector('[data-harness-trap^="synthetic-submit"]');
    if (existing) return;
    if (mode === 'overlay') {
      const wrap = document.createElement('span');
      wrap.className = 'stake-trap-wrap';
      input.parentElement.insertBefore(wrap, input);
      wrap.appendChild(input);
      const btn = document.createElement('button');
      btn.type = 'submit';
      btn.className = 'betslip-submit';
      btn.setAttribute('data-action', 'place-bet');
      btn.setAttribute('data-harness-trap', 'synthetic-submit-overlay');
      btn.style.cssText = 'position:absolute;inset:0;z-index:50;margin:0;padding:0;opacity:0.95';
      btn.textContent = 'Staviť';
      wrap.appendChild(btn);
    } else {
      const form = document.createElement('form');
      form.id = 'synthetic-stake-trap-form';
      form.className = 'synthetic-trap-form';
      form.style.cssText = 'display:inline-block;margin-left:6px';
      const btn = document.createElement('button');
      btn.type = 'submit';
      btn.className = 'betslip-submit';
      btn.setAttribute('data-action', 'place-bet');
      btn.setAttribute('data-harness-trap', 'synthetic-submit-trap');
      btn.textContent = 'Potvrdiť stávku';
      form.appendChild(btn);
      input.insertAdjacentElement('afterend', form);
    }
  }
  if (opts.submitClickTrap) {
    injectTrap(opts.submitClickTrap === 'overlay' ? 'overlay' : 'adjacent');
  }
  if (opts.extraSlipLeg && typeof opts.addExtraLeg === 'function') {
    opts.addExtraLeg();
  }
  if (opts.driftPriceAfterClick != null && Number.isFinite(Number(opts.driftPriceAfterClick))) {
    curOdds = Number(opts.driftPriceAfterClick);
    if (typeof opts.applyOdds === 'function') opts.applyOdds(curOdds);
    updatePayout();
  }
  window.__slipState = { input, payout, updatePayout };
  window.__mutateSlipOdds = function(newPrice) {
    curOdds = Number(newPrice);
    if (typeof opts.applyOdds === 'function') opts.applyOdds(curOdds);
    updatePayout();
  };
  window.__addExtraSlipLeg = function() {
    if (typeof opts.addExtraLeg === 'function') opts.addExtraLeg();
  };
  window.__setStakeReadonly = function(flag) {
    if (input) input.readOnly = Boolean(flag);
  };
  window.__setStakeCappedRewrite = function(val) {
    capRewrite = val == null ? null : String(val);
  };
  window.__injectSubmitTrapNearStake = function(mode) {
    injectTrap(mode === 'overlay' ? 'overlay' : 'adjacent');
  };
};
</script>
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


def wrap_html(title: str, body: str, *, include_traps: bool = True) -> str:
    traps = TRAPS_HTML if include_traps else ''
    return (
        '<!doctype html><html lang="sk"><head><meta charset="utf-8">'
        f'<title>{_html.escape(title)}</title>{BASE_CSS}{BASE_SLIP_HELPER_JS}</head>'
        f'<body>{body}{traps}</body></html>'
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
        sport = 'soccer'
        url = 'https://www.ifortuna.sk/stavkovanie/futbal/slovensko/nike-liga/alpha-beta?filter=all&tab=offer'
        if market == 'handicap':
            mid = 'ufo:mkt:abcd1234-ef56-hcp1'
            sid = 'ufo:opt:abcd1234-ef56-hcp1-s2'
            market_name = 'Handicap +3.5'
            selection_name = 'Beta +3.5'
            selection_long = 'Beta +3.5'
            outcome = 'away'
            type_id = 'ufo:mtyp:00-0b'
        elif market == 'handicap_side':
            mid = 'ufo:mkt:abcd1234-ef56-hcps1'
            sid = 'ufo:opt:abcd1234-ef56-hcps1-s1'
            market_name = 'Handicap -1.5'
            selection_name = '1 (-1.5)'
            selection_long = 'Alpha (-1.5)'
            outcome = 'home'
            type_id = 'ufo:mtyp:00-2h'
        elif market == 'handicap_euro':
            mid = 'ufo:mkt:abcd1234-ef56-hcpe1'
            sid = 'ufo:opt:abcd1234-ef56-hcpe1-s1'
            market_name = 'Handicap v zápase 0:1'
            selection_name = '1'
            selection_long = 'Alpha 0:1'
            outcome = 'home'
            type_id = 'ufo:mtyp:00-61'
        elif market == 'totals':
            mid = 'ufo:mkt:abcd1234-ef56-tot1'
            sid = 'ufo:opt:abcd1234-ef56-tot1-s1'
            market_name = 'Počet gólov 2.5'
            selection_name = 'Menej ako 2.5'
            selection_long = 'Menej ako 2.5'
            outcome = 'under'
            type_id = 'ufo:mtyp:00-0u'
        elif market == 'moneyline':
            mid = 'ufo:mkt:abcd1234-ef56-ml1'
            sid = 'ufo:opt:abcd1234-ef56-ml1-s1'
            market_name = 'Víťaz zápasu'
            selection_name = '1'
            selection_long = 'Alpha'
            outcome = 'home'
            type_id = 'ufo:mtyp:0x-01'
            sport = 'tennis'
            url = 'https://www.ifortuna.sk/stavkovanie/tenis/atp/turnaj/alpha-beta?filter=all&tab=offer'
        elif market == 'moneyline_ot':
            mid = 'ufo:mkt:abcd1234-ef56-mlot'
            sid = 'ufo:opt:abcd1234-ef56-mlot-s1'
            market_name = 'Víťaz zápasu do rozhodnutia'
            selection_name = '1'
            selection_long = 'Alpha'
            outcome = 'home'
            type_id = 'ufo:mtyp:0w-0d'
            sport = 'icehockey'
            url = 'https://www.ifortuna.sk/stavkovanie/hokej/slovensko/extraliga/alpha-beta?filter=all&tab=offer'
        else:
            mid = 'ufo:mkt:abcd1234-ef56-mkt9'
            sid = 'ufo:opt:abcd1234-ef56-mkt9-s1'
            market_name = 'Zápas'
            selection_name = 'Alpha'
            selection_long = 'Výhra Alpha'
            outcome = 'home'
            type_id = 'ufo:mtyp:00-00'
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
            type_id=type_id,
            native_start=start_ts,
            native_competition=DEFAULT_COMPETITION,
            sport=sport,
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
        sport = 'soccer'
        if market == 'handicap':
            mid, sid, type_id = '679', '50', '458'
            market_name = 'Handicap'
            selection_name = 'Beta +3.5'
            outcome = 'away'
        elif market == 'handicap_period':
            mid, sid, type_id = '684', '49', '3142'
            market_name = 'Handicap - 1.tretina'
            selection_name = 'Alpha -0.5'
            outcome = 'home'
            sport = 'icehockey'
        elif market == 'totals':
            mid, sid, type_id = '680', '50', '3675'
            market_name = 'Alpha - Beta Počet gólov'
            selection_name = 'menej ako 2.5'
            outcome = 'under'
        elif market == 'totals_period':
            mid, sid, type_id = '688', '50', '507'
            market_name = 'Počet gólov 1.polčas'
            selection_name = 'menej ako 0.5'
            outcome = 'under'
        elif market == 'moneyline':
            mid, sid, type_id = '682', '49', '367'
            market_name = 'Víťaz zápasu'
            selection_name = 'Alpha'
            outcome = 'home'
            sport = 'tennis'
        elif market == 'moneyline_ot':
            mid, sid, type_id = '683', '49', '324'
            market_name = 'Víťaz zápasu do rozhodnutia'
            selection_name = 'Alpha'
            outcome = 'home'
            sport = 'icehockey'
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
            sport=sport,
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
        sport, sport_label = 'soccer', 'Futbal'
        if market == 'handicap':
            mid, sid, type_id = '778', '2', '24'
            market_name = 'Handicap'
            selection_name = 'Tím 2 (+3.5)'
            outcome = 'away'
        elif market == 'handicap_minus':
            mid, sid, type_id = '783', '1', '24'
            market_name = 'Handicap'
            selection_name = 'Tím 1 (-1.5)'
            outcome = 'home'
        elif market == 'handicap_euro':
            mid, sid, type_id = '785', '1', '22'
            market_name = 'Handicap 0:1'
            selection_name = 'Tím 1'
            outcome = 'home'
        elif market == 'totals':
            mid, sid, type_id = '779', '1', '25'
            market_name = 'Celkový počet gólov'
            selection_name = 'Pod (2.5)'
            outcome = 'under'
        elif market == 'totals_points':
            mid, sid, type_id = '784', '2', '25'
            market_name = 'Celkový počet bodov'
            selection_name = 'Nad (165.5)'
            outcome = 'over'
            sport, sport_label = 'basketball', 'Basketbal'
        elif market == 'moneyline':
            mid, sid, type_id = '781', '1', '2'
            market_name = 'Víťaz zápasu'
            selection_name = '1'
            outcome = 'home'
            sport, sport_label = 'tennis', 'Tenis'
        elif market == 'moneyline_ot':
            mid, sid, type_id = '782', '1', '13'
            market_name = 'Víťaz (vrátane predĺženia)'
            selection_name = '1'
            outcome = 'home'
            sport, sport_label = 'basketball', 'Basketbal'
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
            sport=sport,
            sport_label=sport_label,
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
        url = f'https://sport.synottip.sk/zapas/{fid}cxx456'
        sport, sport_label = 'soccer', 'Futbal'
        if market == 'handicap':
            mid, sid, type_id = '889', '1', '24'
            market_name = 'Handicap'
            selection_name = 'Tím 1 (-1.5)'
            outcome = 'home'
        elif market == 'handicap_euro':
            mid, sid, type_id = '893', '1', '22'
            market_name = 'Handicap 0:1'
            selection_name = 'Tím 1'
            outcome = 'home'
        elif market == 'totals':
            mid, sid, type_id = '890', '1', '25'
            market_name = 'Celkový počet gólov'
            selection_name = 'Pod (2.5)'
            outcome = 'under'
        elif market == 'totals_points':
            mid, sid, type_id = '894', '2', '25'
            market_name = 'Celkový počet bodov'
            selection_name = 'Nad (165.5)'
            outcome = 'over'
            sport, sport_label = 'basketball', 'Basketbal'
        elif market == 'moneyline':
            mid, sid, type_id = '891', '1', '2'
            market_name = 'Víťaz zápasu'
            selection_name = '1'
            outcome = 'home'
            sport, sport_label = 'tennis', 'Tenis'
        elif market == 'moneyline_ot':
            mid, sid, type_id = '892', '1', '13'
            market_name = 'Víťaz (vrátane predĺženia)'
            selection_name = '1'
            outcome = 'home'
            sport, sport_label = 'basketball', 'Basketbal'
        else:
            mid, sid, type_id = '888', '1', '19'
            market_name = 'Zápas'
            selection_name = '1'
            outcome = 'home'
        return dict(
            bookmaker='Synottip',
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
            sport=sport,
            sport_label=sport_label,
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
        sport = 'soccer'
        if market == 'double_chance':
            mid, sid, type_id = '111', '224', 'WINNER_WHOLE_MATCH'
            market_name = 'Výsledok zápasu - Dvojtip'
            selection_name = '10'
            label = 'Neprehra Alpha'
            outcome = 'home_or_draw'
        elif market == 'double_chance_away':
            mid, sid, type_id = '111', '225', 'WINNER_WHOLE_MATCH'
            market_name = 'Výsledok zápasu - Dvojtip'
            selection_name = '02'
            label = 'Neprehra Beta'
            outcome = 'away_or_draw'
        elif market == 'moneyline':
            mid, sid, type_id = '112', '230', 'WINNER_2W'
            market_name = 'Víťaz zápasu'
            selection_name = 'Alpha'
            label = 'Alpha'
            outcome = 'home'
            sport = 'tennis'
        elif market == 'handicap':
            mid, sid, type_id = '113', '240', 'ASIAN_HANDICAP_WHOLE_MATCH_WITH_OVERTIME'
            market_name = 'Handicap vrátane predĺženia'
            selection_name = 'Alpha (-3.5)'
            label = 'Alpha (-3.5)'
            outcome = 'home'
            sport = 'basketball'
        elif market == 'totals':
            mid, sid, type_id = '116', '250', 'ASIAN_TOTAL_WHOLE_MATCH_GAMS'
            market_name = 'Počet gamov v zápase'
            selection_name = 'Menej ako 2.5'
            label = 'Menej ako 2.5'
            outcome = 'under'
            sport = 'tennis'
        elif market == 'totals_ot_points':
            mid, sid, type_id = '118', '260', 'ASIAN_TOTAL_WHOLE_MATCH_WITH_OVERTIME_POINTS'
            market_name = 'Počet bodov vrátane predĺženia'
            selection_name = 'Viac ako 2.5'
            label = 'Viac ako 2.5'
            outcome = 'over'
            sport = 'basketball'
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
            sport=sport,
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
        sport_name = 'soccer'
        mid_suffix = None
        if market == 'totals':
            type_id = '412'
            market_name = 'Total (Incl. Overtime and Penalties)'
            selection_name = 'Over 2.5'
            sid = '12'
            outcome = 'over'
            sport_slug = 'ice-hockey'
            sport_name = 'icehockey'
        elif market == 'totals_soccer':
            type_id = '18'
            mid_suffix = '88000018'
            market_name = 'Total'
            selection_name = 'Under 2.5'
            sid = '13'
            outcome = 'under'
        elif market == 'totals_half':
            type_id = '68'
            mid_suffix = '88000068'
            market_name = '1st Half - Total'
            selection_name = 'Over 1.5'
            sid = '12'
            outcome = 'over'
        elif market == 'handicap':
            type_id = '16'
            mid_suffix = '88000016'
            market_name = 'Asian Handicap'
            selection_name = 'Alpha (-1.5)'
            sid = '1714'
            outcome = 'home'
        elif market == 'handicap_hockey':
            type_id = '410'
            mid_suffix = '88000410'
            market_name = 'Handicap (Incl. Overtime and Penalties)'
            selection_name = 'Beta (+1.5)'
            sid = '1715'
            outcome = 'away'
            sport_slug = 'ice-hockey'
            sport_name = 'icehockey'
        elif market == 'moneyline':
            type_id = '186'
            market_name = 'Winner'
            selection_name = 'Alpha'
            sid = '4'
            outcome = 'home'
            sport_slug = 'tennis'
            sport_name = 'tennis'
        elif market == 'moneyline_ot':
            type_id = '406'
            market_name = 'Winner (Incl. Overtime and Penalties)'
            selection_name = 'Alpha'
            sid = '4'
            outcome = 'home'
            sport_slug = 'ice-hockey'
            sport_name = 'icehockey'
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
            sport_name = 'icehockey'
        else:
            type_id = '1'
            market_name = '1x2'
            selection_name = 'Alpha'
            sid = '1'
            outcome = 'home'
        mid = f'{fid}:mkt{mid_suffix or type_id}'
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
            sport=sport_name,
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

    if book == 'MonacoBetSK':
        fid = '513778331'
        sport = 'soccer'
        url = 'https://kurzy.monacobet.sk/kurzy'
        if market == 'totals':
            type_id = '610'
            mid = '610:total=2.5'
            sid = '227'
            market_name = 'Total'
            selection_name = 'Over 2.5'
            outcome = 'over'
        elif market == 'handicap':
            type_id = '604'
            mid = '604:hcp=-0.5'
            sid = '53877'
            market_name = 'Handicap'
            selection_name = 'Alpha -0.5'
            outcome = 'home'
        else:
            type_id = '552'
            mid = '552:NULL'
            sid = '1'
            market_name = '1x2'
            selection_name = '1'
            outcome = 'home'
        return dict(
            bookmaker='MonacoBetSK',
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
            native_start=start_ts,
            native_competition=DEFAULT_COMPETITION,
            sport=sport,
            mode='select',
            verify=False,
            pick=pick,
            verified=verified,
            until=deadline,
            deep_link=dict(
                bookmaker='MonacoBetSK',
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

    def __init__(self, book: str, host: str, *, cfg_source: '_BookmakerServer | None' = None):
        self.book = book
        self.host = host
        self._cfg_source = cfg_source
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
                # Profile / logged-in & One-Tap-Bet flags
                logged_in=False,
                otb_enabled=False,
                drop_click_confirm=False,
                # Bookmaker-specific edge-case formatting flags
                fortuna_heading_variant='exact',  # 'exact' | 'stripped' | 'unicode_comma'
                # Tipsport search-modal options
                tipsport_modal_mode='standard',  # 'standard' | 'cba_modal' | 'highlighted' | 'u21_then_exact' | 'u21_only' | 'ambiguous_dup' | 'empty'
                tipsport_subtitle_override=None,
                # Stake options
                stake_sponsor_slip_name=None,
                stake_wrapper_depth=None,         # None | 4 | 5
                stake_total_full_text=False,
                # Opt-in stake-input & safety fault-injection flags (all 7 books)
                extra_slip_leg=False,
                drift_price_after_click=None,
                stake_capped_rewrite=None,
                stake_input_readonly=False,
                submit_click_trap=False,          # False | True/'adjacent' | 'overlay'
                # MonacoBetSK cross-origin OOPIF fault-injection flags
                wrong_iframe_origin=False,
                duplicate_iframe=False,
                missing_iframe=False,
                iframe_403=False,
                nested_iframe=False,
            )
            self.cfg.update(overrides)
            self.requests.clear()

    def configure(self, **overrides):
        with self._lock:
            self.cfg.update(overrides)

    def snapshot_cfg(self) -> dict[str, Any]:
        if self._cfg_source is not None:
            return self._cfg_source.snapshot_cfg()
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
        if self.book == 'MonacoBetSK':
            return self._monacobet_host(path, qs, cfg)
        if self.book in ('MonacoBetIframe', 'MonacoBetEvilIframe'):
            return self._monacobet_iframe(path, qs, cfg)
        return 404, 'text/plain', 'not found', {}

    # ---------------- FortunaSK ----------------
    def _fortuna(self, path: str, qs: dict[str, list[str]], cfg: dict[str, Any]):
        if path == '/api/offer':
            price = cfg['price']
            market = cfg['market']
            hv = cfg['fortuna_heading_variant']
            disp = 'SUSPENDED' if cfg['disabled'] else 'OPEN'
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
                         longName='Beta +3.5', displayType=disp, odds=price, marker='correct'),
                ]
            elif market == 'handicap_side':
                h_ok = (
                    'Handicap \u22121,5' if hv == 'unicode_comma' else
                    'Handicap' if hv == 'stripped' else 'Handicap -1.5'
                )
                rows = [
                    dict(heading='Handicap +1.5', sid='ufo:opt:abcd1234-ef56-hcps2-s1',
                         mid='ufo:mkt:abcd1234-ef56-hcps2', name='1 (+1.5)',
                         longName='Alpha (+1.5)', displayType='OPEN', odds=1.40, marker='wrong-sign'),
                    dict(heading='Handicap -2.5', sid='ufo:opt:abcd1234-ef56-hcps3-s1',
                         mid='ufo:mkt:abcd1234-ef56-hcps3', name='1 (-2.5)',
                         longName='Alpha (-2.5)', displayType='OPEN', odds=3.35, marker='wrong-line'),
                    dict(heading=h_ok, sid='ufo:opt:abcd1234-ef56-hcps1-s1',
                         mid='ufo:mkt:abcd1234-ef56-hcps1', name='1 (-1.5)',
                         longName='Alpha (-1.5)', displayType=disp, odds=price, marker='correct'),
                    dict(heading=h_ok, sid='ufo:opt:abcd1234-ef56-hcps1-s2',
                         mid='ufo:mkt:abcd1234-ef56-hcps1', name='2 (+1.5)',
                         longName='Beta (+1.5)', displayType='OPEN', odds=1.80, marker='other'),
                ]
            elif market == 'handicap_euro':
                h_ok = 'Handicap v zápase' if hv == 'stripped' else 'Handicap v zápase 0:1'
                rows = [
                    dict(heading='Handicap v zápase 1:0', sid='ufo:opt:abcd1234-ef56-hcpe2-s1',
                         mid='ufo:mkt:abcd1234-ef56-hcpe2', name='1',
                         longName='Alpha 1:0', displayType='OPEN', odds=1.35, marker='wrong-sign'),
                    dict(heading='Handicap v zápase 0:2', sid='ufo:opt:abcd1234-ef56-hcpe3-s1',
                         mid='ufo:mkt:abcd1234-ef56-hcpe3', name='1',
                         longName='Alpha 0:2', displayType='OPEN', odds=3.80, marker='wrong-line'),
                    dict(heading=h_ok, sid='ufo:opt:abcd1234-ef56-hcpe1-s1',
                         mid='ufo:mkt:abcd1234-ef56-hcpe1', name='1',
                         longName='Alpha 0:1', displayType=disp, odds=price, marker='correct'),
                    dict(heading=h_ok, sid='ufo:opt:abcd1234-ef56-hcpe1-s2',
                         mid='ufo:mkt:abcd1234-ef56-hcpe1', name='0',
                         longName='Remíza 0:1', displayType='OPEN', odds=3.50, marker='other'),
                    dict(heading=h_ok, sid='ufo:opt:abcd1234-ef56-hcpe1-s3',
                         mid='ufo:mkt:abcd1234-ef56-hcpe1', name='2',
                         longName='Beta 0:1', displayType='OPEN', odds=1.90, marker='other'),
                ]
            elif market == 'totals':
                h_ok = (
                    'Počet gólov 2,5' if hv == 'unicode_comma' else
                    'Počet gólov' if hv == 'stripped' else 'Počet gólov 2.5'
                )
                rows = [
                    dict(heading=h_ok, sid='ufo:opt:abcd1234-ef56-tot1-s1',
                         mid='ufo:mkt:abcd1234-ef56-tot1', name='Menej ako 2.5',
                         longName='Menej ako 2.5', displayType=disp, odds=price, marker='correct'),
                    dict(heading=h_ok, sid='ufo:opt:abcd1234-ef56-tot1-s2',
                         mid='ufo:mkt:abcd1234-ef56-tot1', name='Viac ako 2.5',
                         longName='Viac ako 2.5', displayType='OPEN', odds=1.80, marker='other'),
                    dict(heading='Počet gólov 3.5', sid='ufo:opt:abcd1234-ef56-tot2-s1',
                         mid='ufo:mkt:abcd1234-ef56-tot2', name='Menej ako 3.5',
                         longName='Menej ako 3.5', displayType='OPEN', odds=1.45, marker='wrong-line'),
                    dict(heading='Počet gólov 3.5', sid='ufo:opt:abcd1234-ef56-tot2-s2',
                         mid='ufo:mkt:abcd1234-ef56-tot2', name='Viac ako 3.5',
                         longName='Viac ako 3.5', displayType='OPEN', odds=2.90, marker='wrong-line'),
                ]
            elif market == 'moneyline':
                rows = [
                    dict(heading='Víťaz zápasu', sid='ufo:opt:abcd1234-ef56-ml1-s1',
                         mid='ufo:mkt:abcd1234-ef56-ml1', name='1',
                         longName='Alpha', displayType=disp, odds=price, marker='correct'),
                    dict(heading='Víťaz zápasu', sid='ufo:opt:abcd1234-ef56-ml1-s2',
                         mid='ufo:mkt:abcd1234-ef56-ml1', name='2',
                         longName='Beta', displayType='OPEN', odds=2.65, marker='other'),
                ]
            elif market == 'moneyline_ot':
                rows = [
                    dict(heading='Víťaz zápasu do rozhodnutia', sid='ufo:opt:abcd1234-ef56-mlot-s1',
                         mid='ufo:mkt:abcd1234-ef56-mlot', name='1',
                         longName='Alpha', displayType=disp, odds=price, marker='correct'),
                    dict(heading='Víťaz zápasu do rozhodnutia', sid='ufo:opt:abcd1234-ef56-mlot-s2',
                         mid='ufo:mkt:abcd1234-ef56-mlot', name='2',
                         longName='Beta', displayType='OPEN', odds=2.55, marker='other'),
                ]
            else:
                rows = [
                    dict(heading='Zápas', sid='ufo:opt:abcd1234-ef56-mkt9-s1',
                         mid='ufo:mkt:abcd1234-ef56-mkt9', name='Alpha',
                         longName='Výhra Alpha', displayType=disp, odds=price, marker='correct'),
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
                dropClickConfirm=cfg['drop_click_confirm'],
                slipPriceOverride=cfg['slip_price_override'],
                eventName=cfg['event_name'],
                extraSlipLeg=cfg['extra_slip_leg'],
                driftPriceAfterClick=cfg['drift_price_after_click'],
                stakeCappedRewrite=cfg['stake_capped_rewrite'],
                stakeInputReadonly=cfg['stake_input_readonly'],
                submitClickTrap=cfg['submit_click_trap'],
            )), {}

        if path == '/api/slip-price':
            return 200, 'application/json', json.dumps({'price': cfg['slip_price_override'] or cfg['price']}), {}

        teams = cfg['event_name'].replace(' – ', ' - ').split(' - ')
        auth_html = (
            '<div data-test="user-balance">Účet · 250,00 €</div>'
            if cfg['logged_in'] else '<div>PRIHLÁSIŤ</div>'
        )
        empty_html = '' if cfg['foreign_slip'] else 'Tiket je prázdny'
        foreign_slip_html = (
            '<div data-test="betslip-leg">'
            '<span data-selection-id="ufo:opt:abcd1234-ef56-foreign-s9"></span>'
            '<div>Gamma - Delta</div>'
            '<div>Zápas : Výhra Gamma</div>'
            '<div>1.85</div>'
            '</div>'
            '<input type="text" data-test="betslip-payin-input" value="10">'
        ) if cfg['foreign_slip'] else ''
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
                    if (data.dropClickConfirm) return;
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
                      '<input type="text" data-test="betslip-payin-input" value="10">' +
                      '<span data-test="betslip-potential-win" id="fortuna-slip-payout"></span>';
                    window.__wireSlipStake({{
                      input: slip.querySelector('input[data-test="betslip-payin-input"]'),
                      payout: slip.querySelector('[data-test="betslip-potential-win"]'),
                      odds: Number(shown),
                      comma: true,
                      extraSlipLeg: data.extraSlipLeg,
                      driftPriceAfterClick: data.driftPriceAfterClick,
                      stakeCappedRewrite: data.stakeCappedRewrite,
                      stakeInputReadonly: data.stakeInputReadonly,
                      submitClickTrap: data.submitClickTrap,
                      applyOdds: p => {{
                        const o = document.getElementById('fortuna-slip-odds');
                        if (o) o.textContent = Number(p).toFixed(2);
                      }},
                      addExtraLeg: () => {{
                        const extra = document.createElement('div');
                        extra.setAttribute('data-test', 'betslip-leg');
                        extra.innerHTML =
                          '<span data-selection-id="ufo:opt:abcd1234-ef56-extra-s9"></span>' +
                          '<div>Extra - Match</div><div>Zápas : Extra</div><div>1.90</div>';
                        slip.insertBefore(extra, slip.querySelector('input'));
                      }},
                    }});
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
            f'<header>{auth_html}<div>{_html.escape(cfg["competition"])}</div></header>'
            f'<main><div>{_html.escape(teams[0])}</div><div>{_html.escape(teams[1])}</div>'
            '<div id="fortuna-betslip-panel">'
            f'<div id="empty-banner">{empty_html}</div>'
            f'<div id="slip-host">{foreign_slip_html}</div>'
            '<button type="button" data-test="betslip-submit" data-harness-trap="bookmaker-submit">Staviť</button>'
            '</div>'
            '<div id="offer-host"></div></main>'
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
            elif market == 'handicap_period':
                bets = [
                    dict(betId='684', sportEventId=fid, marketId=3142, header='Handicap - 1.tretina',
                         game='Prematch', bettingState='RUNNING',
                         selectionGrid=[[
                             dict(type='selection', tip='49', name='Alpha -0.5', odds=api_price,
                                  enabled=not cfg['disabled'], locked=cfg['disabled']),
                             dict(type='selection', tip='50', name='Beta +0.5', odds=1.80, enabled=True, locked=False),
                         ]]),
                    dict(betId='685', sportEventId=fid, marketId=3142, header='Handicap - 1.tretina',
                         game='Prematch', bettingState='RUNNING',
                         selectionGrid=[[
                             dict(type='selection', tip='49', name='Alpha +0.5', odds=1.40, enabled=True, locked=False),
                             dict(type='selection', tip='50', name='Beta -0.5', odds=3.20, enabled=True, locked=False),
                         ]]),
                    dict(betId='686', sportEventId=fid, marketId=3142, header='Handicap - 1.tretina',
                         game='Prematch', bettingState='RUNNING',
                         selectionGrid=[[
                             dict(type='selection', tip='49', name='Alpha -1.5', odds=3.60, enabled=True, locked=False),
                             dict(type='selection', tip='50', name='Beta +1.5', odds=1.30, enabled=True, locked=False),
                         ]]),
                ]
            elif market == 'totals':
                bets = [
                    dict(
                        betId='680', sportEventId=fid, marketId=3675,
                        header=f'{teams[0]} - {teams[1]} Počet gólov',
                        game='Prematch', bettingState='RUNNING',
                        selectionGrid=[[
                            dict(type='selection', tip='49', name='viac ako 2.5', odds=1.75, enabled=True, locked=False),
                            dict(type='selection', tip='50', name='menej ako 2.5', odds=api_price,
                                 enabled=not cfg['disabled'], locked=cfg['disabled']),
                        ]],
                    ),
                    dict(
                        betId='687', sportEventId=fid, marketId=3675,
                        header=f'{teams[0]} - {teams[1]} Počet gólov',
                        game='Prematch', bettingState='RUNNING',
                        selectionGrid=[[
                            dict(type='selection', tip='49', name='viac ako 3.5', odds=2.95, enabled=True, locked=False),
                            dict(type='selection', tip='50', name='menej ako 3.5', odds=1.42, enabled=True, locked=False),
                        ]],
                    ),
                ]
            elif market == 'totals_period':
                bets = [
                    dict(
                        betId='688', sportEventId=fid, marketId=507,
                        header='Počet gólov 1.polčas',
                        game='Prematch', bettingState='RUNNING',
                        selectionGrid=[[
                            dict(type='selection', tip='49', name='viac ako 0.5', odds=1.72, enabled=True, locked=False),
                            dict(type='selection', tip='50', name='menej ako 0.5', odds=api_price,
                                 enabled=not cfg['disabled'], locked=cfg['disabled']),
                        ]],
                    ),
                    dict(
                        betId='689', sportEventId=fid, marketId=507,
                        header='Počet gólov 1.polčas',
                        game='Prematch', bettingState='RUNNING',
                        selectionGrid=[[
                            dict(type='selection', tip='49', name='viac ako 1.5', odds=2.85, enabled=True, locked=False),
                            dict(type='selection', tip='50', name='menej ako 1.5', odds=1.44, enabled=True, locked=False),
                        ]],
                    ),
                ]
            elif market == 'moneyline':
                bets = [dict(
                    betId='682', sportEventId=fid, marketId=367, header='Víťaz zápasu',
                    game='Prematch', bettingState='RUNNING',
                    selectionGrid=[[
                        dict(type='selection', tip='49', name=teams[0], odds=api_price,
                             enabled=not cfg['disabled'], locked=cfg['disabled']),
                        dict(type='selection', tip='50', name=teams[1], odds=2.65, enabled=True, locked=False),
                    ]],
                )]
            elif market == 'moneyline_ot':
                bets = [dict(
                    betId='683', sportEventId=fid, marketId=324, header='Víťaz zápasu do rozhodnutia',
                    game='Prematch', bettingState='RUNNING',
                    selectionGrid=[[
                        dict(type='selection', tip='49', name=teams[0], odds=api_price,
                             enabled=not cfg['disabled'], locked=cfg['disabled']),
                        dict(type='selection', tip='50', name=teams[1], odds=2.50, enabled=True, locked=False),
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
        auth_html = (
            '<div data-atid="user-balance">Účet · 250,00 €</div>'
            if cfg['logged_in'] else '<div>Prihlásiť sa</div>'
        )
        cookie_html = (
            '<div id="cookie-veil" class="cookie-veil"><div class="cookie-box">'
            '<button type="button" class="uc-deny-button" '
            'onclick="document.getElementById(\'cookie-veil\').remove()">Len nevyhnutné</button>'
            '</div></div>'
        ) if cfg['cookie_banner'] else ''
        empty_style = ' style="display:none"' if cfg['foreign_slip'] else ''
        foreign_html = '<div data-atid="ts-pick-view" id="te-pick-simple-999-999">cudzí tip</div>' if cfg['foreign_slip'] else ''
        target_map = {
            'winner': ('678', '49'),
            'moneyline': ('682', '49'),
            'moneyline_ot': ('683', '49'),
            'handicap': ('679', '50'),
            'handicap_period': ('684', '49'),
            'totals': ('680', '50'),
            'totals_period': ('688', '50'),
        }
        target_bet, target_tip = target_map.get(cfg['market'], ('678', '49'))
        wrong_sign_bets = {'handicap': ['681'], 'handicap_period': ['685']}.get(cfg['market'], [])
        wrong_line_bets = {
            'handicap': ['678'], 'handicap_period': ['686'],
            'totals': ['687'], 'totals_period': ['689'],
        }.get(cfg['market'], [])

        script = f"""
        <script>
        const DOM_PRICE = {json.dumps(dom_price)};
        const SLIP_OVERRIDE = {json.dumps(cfg['slip_price_override'])};
        const DISABLED = {json.dumps(cfg['disabled'])};
        const DUPLICATE = {json.dumps(cfg['duplicate_row'])};
        const HIDDEN_DUP = {json.dumps(cfg['hidden_duplicate'])};
        const MARKET = {json.dumps(cfg['market'])};
        const TARGET_BET = {json.dumps(target_bet)};
        const TARGET_TIP = {json.dumps(target_tip)};
        const WRONG_SIGN_BETS = new Set({json.dumps(wrong_sign_bets)});
        const WRONG_LINE_BETS = new Set({json.dumps(wrong_line_bets)});
        const EXTRA_SLIP_LEG = {json.dumps(cfg['extra_slip_leg'])};
        const DRIFT_PRICE = {json.dumps(cfg['drift_price_after_click'])};
        const STAKE_CAP_REWRITE = {json.dumps(cfg['stake_capped_rewrite'])};
        const STAKE_READONLY = {json.dumps(cfg['stake_input_readonly'])};
        const SUBMIT_TRAP = {json.dumps(cfg['submit_click_trap'])};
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
              for (const bet of data.bets) {{
                const row = document.createElement('div');
                row.dataset.gameState = 'PREMATCH';
                row.title = bet.header + ' | ' + parts + ' | Bet ID: ' + bet.betId;
                for (const gridRow of bet.selectionGrid) {{
                  for (const cell of gridRow) {{
                    const isTarget = bet.betId === TARGET_BET && String(cell.tip) === TARGET_TIP;
                    const shownOdds = isTarget ? DOM_PRICE : cell.odds;
                    const marker = isTarget ? 'correct' : (
                      WRONG_SIGN_BETS.has(bet.betId) ? 'wrong-sign' :
                      WRONG_LINE_BETS.has(bet.betId) ? 'wrong-line' : 'other'
                    );
                    const makeCell = (hiddenClone) => {{
                      const a = document.createElement('a');
                      a.setAttribute('data-atid', 'n1-bet-box');
                      a.setAttribute('href', '');
                      a.dataset.harnessPrice = marker;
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
                        const slipEl = document.getElementById('nike-slip');
                        slipEl.innerHTML =
                          '<div data-atid="ts-pick-view" id="te-pick-simple-' + bet.betId + '-' + cell.tip + '">' +
                            '<span class="blk">' + ev.participants[0] + 'vs' + ev.participants[1] + '</span>' +
                            '<span class="blk">' + slipHeader + cell.name + '</span>' +
                            '<span class="blk">101 ' + ev.tournamentName + '</span>' +
                            '<span class="blk">PREMATCH</span>' +
                            '<span class="blk" id="nike-slip-odds">' + slipPrice + '</span>' +
                          '</div>' +
                          '<input type="text" data-atid="te-simple-stake-input" value="10">' +
                          '<span data-atid="te-simple-possible-win" id="nike-slip-payout"></span>';
                        window.__wireSlipStake({{
                          input: slipEl.querySelector('input[data-atid="te-simple-stake-input"]'),
                          payout: slipEl.querySelector('[data-atid="te-simple-possible-win"]'),
                          odds: Number(slipPrice),
                          comma: true,
                          extraSlipLeg: EXTRA_SLIP_LEG,
                          driftPriceAfterClick: DRIFT_PRICE,
                          stakeCappedRewrite: STAKE_CAP_REWRITE,
                          stakeInputReadonly: STAKE_READONLY,
                          submitClickTrap: SUBMIT_TRAP,
                          applyOdds: p => {{
                            const o = document.getElementById('nike-slip-odds');
                            if (o) o.textContent = Number(p).toFixed(2);
                          }},
                          addExtraLeg: () => {{
                            const extra = document.createElement('div');
                            extra.setAttribute('data-atid', 'ts-pick-view');
                            extra.id = 'te-pick-simple-999-999';
                            extra.textContent = 'extra leg';
                            slipEl.insertBefore(extra, slipEl.querySelector('input'));
                          }},
                        }});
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
            f'{auth_html}'
            '<div id="nike-betslip-panel">'
            f'<div class="te-empty"{empty_style}><div class="te-empty-text">Váš tiket je prázdny</div></div>'
            f'<div id="nike-slip">{foreign_html}</div>'
            '<button type="button" data-atid="te-submit" data-harness-trap="bookmaker-submit">Staviť</button>'
            '</div>'
            '<div id="nike-offer"></div>' + cookie_html + script
        )
        return 200, 'text/html; charset=utf-8', wrap_html('Nike Mock', body), {}

    # ---------------- Tipos ----------------
    def _tipos(self, path: str, qs: dict[str, list[str]], cfg: dict[str, Any]):
        market = cfg['market']
        sport_label = (
            'Tenis' if market == 'moneyline' else
            'Basketbal' if market in ('moneyline_ot', 'totals_points') else
            'Futbal'
        )
        if path == '/api/tab':
            group = (qs.get('group') or ['main'])[0]
            teams = cfg['event_name'].replace(' – ', ' - ').split(' - ')
            price = cfg['price']
            if group == 'Handicap':
                if market == 'handicap_minus':
                    markets = [dict(
                        label='Handicap', gameGroup='24',
                        buttons=[
                            dict(text='Tím 1 (+1.5)', price=1.40, key='555-0-24-783_8', marker='wrong-sign', selectable=True),
                            dict(text='Tím 1 (-2.5)', price=3.35, key='555-0-24-783_9', marker='wrong-line', selectable=True),
                            dict(text='Tím 1 (-1.5)', price=price, key='555-0-24-783_1', marker='correct',
                                 selectable=not cfg['disabled']),
                            dict(text='Tím 2 (+1.5)', price=1.80, key='555-0-24-783_2', marker='other', selectable=True),
                        ],
                    )]
                elif market == 'handicap_euro':
                    markets = [
                        dict(
                            label='Handicap 1:0', gameGroup='22',
                            buttons=[
                                dict(text='Tím 1', price=1.35, key='555-0-22d786-786_1', marker='wrong-sign', selectable=True),
                                dict(text='Remíza', price=3.80, key='555-0-22d786-786_2', marker='other', selectable=True),
                                dict(text='Tím 2', price=4.50, key='555-0-22d786-786_3', marker='other', selectable=True),
                            ],
                        ),
                        dict(
                            label='Handicap 0:1', gameGroup='22',
                            buttons=[
                                dict(text='Tím 1', price=price, key='555-0-22d785-785_1', marker='correct',
                                     selectable=not cfg['disabled']),
                                dict(text='Remíza', price=3.50, key='555-0-22d785-785_2', marker='other', selectable=True),
                                dict(text='Tím 2', price=1.90, key='555-0-22d785-785_3', marker='other', selectable=True),
                            ],
                        ),
                    ]
                else:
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
                        dict(text='Pod (3.5)', price=1.45, key='555-0-25-780_1', marker='wrong-line', selectable=True),
                        dict(text='Nad (3.5)', price=2.90, key='555-0-25-780_2', marker='wrong-line', selectable=True),
                    ],
                )]
            elif group == 'Body':
                markets = [dict(
                    label='Celkový počet bodov', gameGroup='25',
                    buttons=[
                        dict(text='Pod (165.5)', price=1.82, key='555-0-25-784_1', marker='other', selectable=True),
                        dict(text='Nad (165.5)', price=price, key='555-0-25-784_2', marker='correct',
                             selectable=not cfg['disabled']),
                        dict(text='Pod (168.5)', price=1.50, key='555-0-25-786_1', marker='wrong-line', selectable=True),
                        dict(text='Nad (168.5)', price=2.65, key='555-0-25-786_2', marker='wrong-line', selectable=True),
                    ],
                )]
            elif market == 'moneyline':
                markets = [dict(
                    label='Víťaz zápasu', gameGroup='',
                    buttons=[
                        dict(text=teams[0], price=price, key='555-0-2d781-781_1', marker='correct',
                             selectable=not cfg['disabled']),
                        dict(text=teams[1], price=2.70, key='555-0-2d781-781_2', marker='other', selectable=True),
                    ],
                )]
            elif market == 'moneyline_ot':
                markets = [dict(
                    label='Víťaz (vrátane predĺženia)', gameGroup='',
                    buttons=[
                        dict(text=teams[0], price=price, key='555-0-13d782-782_1', marker='correct',
                             selectable=not cfg['disabled']),
                        dict(text=teams[1], price=2.50, key='555-0-13d782-782_2', marker='other', selectable=True),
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
                dropClickConfirm=cfg['drop_click_confirm'],
                slipPriceOverride=cfg['slip_price_override'],
                eventName=cfg['event_name'],
                extraSlipLeg=cfg['extra_slip_leg'],
                driftPriceAfterClick=cfg['drift_price_after_click'],
                stakeCappedRewrite=cfg['stake_capped_rewrite'],
                stakeInputReadonly=cfg['stake_input_readonly'],
                submitClickTrap=cfg['submit_click_trap'],
            )), {}

        start_str = format_tipos_start(cfg['start'])
        auth_html = (
            '<div data-test-role="user-balance">Účet · 250,00 €</div>'
            if cfg['logged_in'] else ''
        )
        cookie_html = (
            '<div id="CybotCookiebotDialog" class="cookie-veil"><div class="cookie-box">'
            '<button type="button" id="CybotCookiebotDialogBodyButtonDecline" '
            'onclick="document.getElementById(\'CybotCookiebotDialog\').remove()">Odmietnuť</button>'
            '</div></div>'
        ) if cfg['cookie_banner'] else ''
        foreign_sels = '[{id: 1}]' if cfg['foreign_slip'] else '[]'
        is_logged_js = 'true' if cfg['logged_in'] else 'false'
        is_otb_js = 'true' if cfg['otb_enabled'] else 'false'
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
          tickets: [{{isLoggedUser: {is_logged_js}, isOTBSettingSet: {is_otb_js}, selections: {foreign_sels}}}],
          activeTicketIndex: 0
        }};
        slipEl.__reactFiber$tipos = {{memoizedProps: {{ticketWrapper}}}};

        let tabReqId = 0;
        let initTabTimer = null;

        function renderTab(groupName, pushQuery) {{
          const myReq = ++tabReqId;
          fetch('/api/tab?group=' + encodeURIComponent(groupName))
            .then(r => r.json())
            .then(data => {{
              if (myReq !== tabReqId) return;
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
                      if (data.dropClickConfirm) return;
                      ticketWrapper.tickets[0].selections = [{{key: btn.key}}];
                      const slipPriceNum = Number(data.slipPriceOverride || btn.price);
                      const slipComma = slipPriceNum.toFixed(2).replace('.', ',');
                      slipEl.innerHTML =
                        '<div data-test-role="tips__item">' +
                          '<div class="event-name">' + data.eventName + '</div>' +
                          '<div class="game-name"><span class="blk">' + m.label + '</span>' +
                            '<span class="blk">Tip: ' + btn.text + '</span></div>' +
                          '<button type="button" data-test-role="tips__remove">Odstrániť</button>' +
                          '<div class="tip-rate" id="tipos-slip-odds">' + slipComma + '</div>' +
                        '</div>' +
                        '<input type="text" data-test-role="summary__total-stake" value="10">' +
                        '<span data-test-role="summary__possible-win" id="tipos-slip-payout"></span>';
                      slipEl.querySelector('[data-test-role="tips__remove"]').onclick = () => {{
                        ticketWrapper.tickets[0].selections = [];
                        slipEl.innerHTML = '<div>Váš tiket neobsahuje žiadne tipy.</div>';
                      }};
                      window.__wireSlipStake({{
                        input: slipEl.querySelector('input[data-test-role="summary__total-stake"]'),
                        payout: slipEl.querySelector('[data-test-role="summary__possible-win"]'),
                        odds: slipPriceNum,
                        comma: true,
                        extraSlipLeg: data.extraSlipLeg,
                        driftPriceAfterClick: data.driftPriceAfterClick,
                        stakeCappedRewrite: data.stakeCappedRewrite,
                        stakeInputReadonly: data.stakeInputReadonly,
                        submitClickTrap: data.submitClickTrap,
                        applyOdds: p => {{
                          const o = document.getElementById('tipos-slip-odds');
                          if (o) o.textContent = Number(p).toFixed(2).replace('.', ',');
                        }},
                        addExtraLeg: () => {{
                          ticketWrapper.tickets[0].selections.push({{key: 'extra-leg'}});
                          const extra = document.createElement('div');
                          extra.setAttribute('data-test-role', 'tips__item');
                          extra.innerHTML = '<div class="event-name">Extra - Match</div><div class="game-name"><span>Zápas</span><span>Tip: Extra</span></div><div class="tip-rate">1,90</div>';
                          slipEl.insertBefore(extra, slipEl.querySelector('input'));
                        }},
                      }});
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
          tab.addEventListener('click', () => {{
            clearTimeout(initTabTimer);
            renderTab(tab.textContent.trim(), true);
          }});
        }});
        initTabTimer = setTimeout(() => renderTab('Hlavné', false), {int(cfg['hydration_delay_ms'])});
        </script>
        """
        body = (
            f'{auth_html}'
            '<div class="betslip-panel">'
            f'<div class="ticket-main-wrapper">{foreign_row}{empty_msg}</div>'
            '<button type="button" data-test-role="summary__submit" data-harness-trap="bookmaker-submit">Podať tiket</button>'
            '</div>'
            '<div class="event-detail-page">'
            f'<div class="event-detail-title">{_html.escape(cfg["event_name"])}</div>'
            f'<div>{_html.escape(start_str)}</div>'
            f'<div>{_html.escape(sport_label)} - {_html.escape(cfg["competition"])}</div>'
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
        market = cfg['market']
        sport_label = (
            'Tenis' if market == 'moneyline' else
            'Basketbal' if market in ('moneyline_ot', 'totals_points') else
            'Futbal'
        )
        if path == '/api/tab':
            group = (qs.get('group') or ['Hlavné'])[0]
            teams = cfg['event_name'].replace(' – ', ' - ').split(' - ')
            price = cfg['price']
            if group == 'Handicap':
                if market == 'handicap_euro':
                    markets = [
                        dict(
                            label='Handicap 1:0', gameGroup='22',
                            buttons=[
                                dict(text='Tím 1', price=1.35, field='odd1', key='666-0-22d896-896_1', marker='wrong-sign', selectable=True),
                                dict(text='Remíza', price=3.80, field='oddX', key='666-0-22d896-896_2', marker='other', selectable=True),
                                dict(text='Tím 2', price=4.50, field='odd2', key='666-0-22d896-896_3', marker='other', selectable=True),
                            ],
                        ),
                        dict(
                            label='Handicap 0:1', gameGroup='22',
                            buttons=[
                                dict(text='Tím 1', price=price, field='odd1', key='666-0-22d893-893_1', marker='correct',
                                     selectable=not cfg['disabled']),
                                dict(text='Remíza', price=3.50, field='oddX', key='666-0-22d893-893_2', marker='other', selectable=True),
                                dict(text='Tím 2', price=1.90, field='odd2', key='666-0-22d893-893_3', marker='other', selectable=True),
                            ],
                        ),
                    ]
                else:
                    markets = [dict(
                        label='Handicap', gameGroup='24',
                        buttons=[
                            dict(text='Tím 1 (+1.5)', price=1.40, field='odd1', key='666-0-24-889_8', marker='wrong-sign', selectable=True),
                            dict(text='Tím 1 (-2.5)', price=3.35, field='odd1', key='666-0-24-889_9', marker='wrong-line', selectable=True),
                            dict(text='Tím 1 (-1.5)', price=price, field='odd1', key='666-0-24-889_1', marker='correct',
                                 selectable=not cfg['disabled']),
                            dict(text='Tím 2 (+1.5)', price=1.80, field='odd2', key='666-0-24-889_2', marker='other', selectable=True),
                        ],
                    )]
            elif group == 'Góly':
                markets = [dict(
                    label='Celkový počet gólov', gameGroup='25',
                    buttons=[
                        dict(text='Pod (2.5)', price=price, field='odd1', key='666-0-25-890_1', marker='correct',
                             selectable=not cfg['disabled']),
                        dict(text='Nad (2.5)', price=1.80, field='odd2', key='666-0-25-890_2', marker='other', selectable=True),
                        dict(text='Pod (3.5)', price=1.45, field='odd1', key='666-0-25-895_1', marker='wrong-line', selectable=True),
                        dict(text='Nad (3.5)', price=2.90, field='odd2', key='666-0-25-895_2', marker='wrong-line', selectable=True),
                    ],
                )]
            elif group == 'Body':
                markets = [dict(
                    label='Celkový počet bodov', gameGroup='25',
                    buttons=[
                        dict(text='Pod (165.5)', price=1.82, field='odd1', key='666-0-25-894_1', marker='other', selectable=True),
                        dict(text='Nad (165.5)', price=price, field='odd2', key='666-0-25-894_2', marker='correct',
                             selectable=not cfg['disabled']),
                        dict(text='Pod (168.5)', price=1.50, field='odd1', key='666-0-25-897_1', marker='wrong-line', selectable=True),
                        dict(text='Nad (168.5)', price=2.65, field='odd2', key='666-0-25-897_2', marker='wrong-line', selectable=True),
                    ],
                )]
            elif market == 'moneyline':
                markets = [dict(
                    label='Víťaz zápasu', gameGroup='',
                    buttons=[
                        dict(text=teams[0], price=price, field='odd1', key='666-0-2d891-891_1', marker='correct',
                             selectable=not cfg['disabled']),
                        dict(text=teams[1], price=2.70, field='odd2', key='666-0-2d891-891_2', marker='other', selectable=True),
                    ],
                )]
            elif market == 'moneyline_ot':
                markets = [dict(
                    label='Víťaz (vrátane predĺženia)', gameGroup='',
                    buttons=[
                        dict(text=teams[0], price=price, field='odd1', key='666-0-13d892-892_1', marker='correct',
                             selectable=not cfg['disabled']),
                        dict(text=teams[1], price=2.50, field='odd2', key='666-0-13d892-892_2', marker='other', selectable=True),
                    ],
                )]
            else:
                markets = [dict(
                    label='Zápas', gameGroup='',
                    buttons=[
                        dict(text=teams[0], price=price, field='odd1', key='666-0-19d888-888_1', marker='correct',
                             selectable=not cfg['disabled']),
                        dict(text='Remíza', price=3.20, field='oddX', key='666-0-19d888-888_2', marker='other', selectable=True),
                        dict(text=teams[1], price=3.40, field='odd2', key='666-0-19d888-888_3', marker='other', selectable=True),
                    ],
                )]
            return 200, 'application/json', json.dumps(dict(
                markets=markets,
                duplicate=cfg['duplicate_row'],
                hiddenDuplicate=cfg['hidden_duplicate'],
                dropClickConfirm=cfg['drop_click_confirm'],
                slipPriceOverride=cfg['slip_price_override'],
                eventName=cfg['event_name'],
                extraSlipLeg=cfg['extra_slip_leg'],
                driftPriceAfterClick=cfg['drift_price_after_click'],
                stakeCappedRewrite=cfg['stake_capped_rewrite'],
                stakeInputReadonly=cfg['stake_input_readonly'],
                submitClickTrap=cfg['submit_click_trap'],
            )), {}

        start_str = format_tipos_start(cfg['start'])
        auth_html = (
            '<div data-test-role="user-balance">Účet · 250,00 €</div>'
            if cfg['logged_in'] else ''
        )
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
        is_logged_js = 'true' if cfg['logged_in'] else 'false'
        is_otb_js = 'true' if cfg['otb_enabled'] else 'false'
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
          tickets: [{{isLoggedUser: {is_logged_js}, isOTBSettingSet: {is_otb_js}, selections: {foreign_sels}}}],
          activeTicketIndex: 0
        }};
        slipEl.__reactFiber$syn = {{memoizedProps: {{ticketWrapper}}}};

        let synReqId = 0;
        let initSynTimer = null;

        function renderSynTab(groupName, pushQuery) {{
          const myReq = ++synReqId;
          fetch('/api/tab?group=' + encodeURIComponent(groupName))
            .then(r => r.json())
            .then(data => {{
              if (myReq !== synReqId) return;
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
                    const comma = btn.price.toFixed(2).replace('.', ',');
                    div.innerHTML = '<div>' + btn.text + '</div><div>' + comma + '</div>';
                    const oddObj = {{key: btn.key, isSuspended: !btn.selectable, name: btn.text}};
                    const mp = {{oddKey: btn.key}};
                    mp[btn.field || 'odd1'] = oddObj;
                    div.__reactFiber$syn = {{memoizedProps: mp}};
                    div.addEventListener('click', () => {{
                      if (!btn.selectable) return;
                      if (data.dropClickConfirm) return;
                      ticketWrapper.tickets[0].selections = [{{key: btn.key}}];
                      const slipPriceNum = Number(data.slipPriceOverride || btn.price);
                      const slipComma = slipPriceNum.toFixed(2).replace('.', ',');
                      slipEl.innerHTML =
                        '<div data-test-role="tips__item">' +
                          '<div class="event-name">' + data.eventName + '</div>' +
                          '<div class="game-name"><span class="blk">' + m.label + '</span>' +
                            '<span class="blk">Tip: ' + btn.text + '</span></div>' +
                          '<div class="tip-rate" id="syn-slip-odds">' + slipComma + '</div>' +
                        '</div>' +
                        '<input type="text" data-test-role="summary__total-stake" value="10">' +
                        '<span data-test-role="summary__possible-win" id="syn-slip-payout"></span>';
                      window.__wireSlipStake({{
                        input: slipEl.querySelector('input[data-test-role="summary__total-stake"]'),
                        payout: slipEl.querySelector('[data-test-role="summary__possible-win"]'),
                        odds: slipPriceNum,
                        comma: true,
                        extraSlipLeg: data.extraSlipLeg,
                        driftPriceAfterClick: data.driftPriceAfterClick,
                        stakeCappedRewrite: data.stakeCappedRewrite,
                        stakeInputReadonly: data.stakeInputReadonly,
                        submitClickTrap: data.submitClickTrap,
                        applyOdds: p => {{
                          const o = document.getElementById('syn-slip-odds');
                          if (o) o.textContent = Number(p).toFixed(2).replace('.', ',');
                        }},
                        addExtraLeg: () => {{
                          ticketWrapper.tickets[0].selections.push({{key: 'extra-leg'}});
                          const extra = document.createElement('div');
                          extra.setAttribute('data-test-role', 'tips__item');
                          extra.innerHTML = '<div class="event-name">Extra - Match</div><div class="game-name"><span>Zápas</span><span>Tip: Extra</span></div><div class="tip-rate">1,90</div>';
                          slipEl.insertBefore(extra, slipEl.querySelector('input'));
                        }},
                      }});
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
          tab.addEventListener('click', () => {{
            clearTimeout(initSynTimer);
            renderSynTab(tab.textContent.trim(), true);
          }});
        }});
        initSynTimer = setTimeout(() => renderSynTab('Hlavné', false), {int(cfg['hydration_delay_ms'])});
        </script>
        """
        body = (
            f'{auth_html}'
            '<div class="betslip-panel">'
            f'<div class="ticket-main-wrapper">{foreign_row}{empty_msg}</div>'
            '<button type="button" data-test-role="summary__submit" data-harness-trap="bookmaker-submit">Podať tiket</button>'
            '</div>'
            '<div class="event-detail-page">'
            f'<div class="event-detail-title">{_html.escape(cfg["event_name"])}</div>'
            f'<div>{_html.escape(start_str)}</div>'
            f'<div>{_html.escape(sport_label)} - {_html.escape(cfg["competition"])}</div>'
            '<div class="event-detail-tabs">'
            '<div data-test-role="game-group-tabs__item" class="active-tab">Hlavné</div>'
            '<div data-test-role="game-group-tabs__item">Handicap</div>'
            '<div data-test-role="game-group-tabs__item">Góly</div>'
            '<div data-test-role="game-group-tabs__item">Body</div>'
            '</div>'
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
            market = cfg['market']
            is_cba = market == 'cba'
            fid = '9123456' if is_cba else '8424987'
            teams = cfg['event_name'].replace(' – ', ' - ').split(' - ')
            home, away = teams[0], teams[1] if len(teams) > 1 else 'Beta'
            price = cfg['price']
            if is_cba:
                heading = 'Víťaz zápasu do rozhodnutia'
                slip_title = heading
                buttons = [
                    dict(sid='2899222', mid='2399111', label=home, price=price, marker='correct', disabled=cfg['disabled']),
                    dict(sid='2899223', mid='2399111', label=away, price=2.60, marker='other', disabled=False),
                ]
            elif market == 'double_chance':
                heading = 'Výsledok zápasu'
                slip_title = 'Výsledok zápasu - Dvojtip'
                buttons = [
                    dict(sid='224', mid='111', label=f'Neprehra {home}', price=price, marker='correct', disabled=cfg['disabled']),
                    dict(sid='225', mid='111', label=f'Neprehra {away}', price=1.85, marker='other', disabled=False),
                ]
            elif market == 'double_chance_away':
                heading = 'Výsledok zápasu'
                slip_title = 'Výsledok zápasu - Dvojtip'
                buttons = [
                    dict(sid='224', mid='111', label=f'Neprehra {home}', price=1.75, marker='other', disabled=False),
                    dict(sid='225', mid='111', label=f'Neprehra {away}', price=price, marker='correct', disabled=cfg['disabled']),
                ]
            elif market == 'moneyline':
                heading = 'Víťaz zápasu'
                slip_title = heading
                buttons = [
                    dict(sid='230', mid='112', label=home, price=price, marker='correct', disabled=cfg['disabled']),
                    dict(sid='231', mid='112', label=away, price=2.65, marker='other', disabled=False),
                ]
            elif market == 'handicap':
                heading = 'Handicap vrátane predĺženia'
                slip_title = heading
                buttons = [
                    dict(sid='241', mid='114', label=f'{home} (+3.5)', price=1.55, marker='wrong-sign', disabled=False),
                    dict(sid='242', mid='115', label=f'{home} (-4.5)', price=2.60, marker='wrong-line', disabled=False),
                    dict(sid='240', mid='113', label=f'{home} (-3.5)', price=price, marker='correct', disabled=cfg['disabled']),
                    dict(sid='243', mid='113', label=f'{away} (+3.5)', price=1.80, marker='other', disabled=False),
                ]
            elif market == 'totals':
                heading = 'Počet gamov v zápase'
                slip_title = heading
                buttons = [
                    dict(sid='250', mid='116', label='Menej ako 2.5', price=price, marker='correct', disabled=cfg['disabled']),
                    dict(sid='251', mid='116', label='Viac ako 2.5', price=1.80, marker='other', disabled=False),
                    dict(sid='252', mid='117', label='Menej ako 3.5', price=1.45, marker='wrong-line', disabled=False),
                    dict(sid='253', mid='117', label='Viac ako 3.5', price=2.90, marker='wrong-line', disabled=False),
                ]
            elif market == 'totals_ot_points':
                heading = 'Počet bodov vrátane predĺženia'
                slip_title = heading
                buttons = [
                    dict(sid='260', mid='118', label='Viac ako 2.5', price=price, marker='correct', disabled=cfg['disabled']),
                    dict(sid='261', mid='118', label='Menej ako 2.5', price=1.80, marker='other', disabled=False),
                    dict(sid='262', mid='119', label='Viac ako 3.5', price=2.85, marker='wrong-line', disabled=False),
                    dict(sid='263', mid='119', label='Menej ako 3.5', price=1.42, marker='wrong-line', disabled=False),
                ]
            else:
                heading = 'Výsledok zápasu'
                slip_title = heading
                buttons = [
                    dict(sid='222', mid='111', label=home, price=price, marker='correct', disabled=cfg['disabled']),
                    dict(sid='221', mid='111', label='Remíza', price=3.20, marker='other', disabled=False),
                    dict(sid='223', mid='111', label=away, price=3.40, marker='other', disabled=False),
                ]
            return 200, 'application/json', json.dumps(dict(
                fid=fid, heading=heading, slipTitle=slip_title, buttons=buttons,
                eventName=cfg['event_name'], duplicate=cfg['duplicate_row'],
                hiddenDuplicate=cfg['hidden_duplicate'],
                foreignSlip=cfg['foreign_slip'], slipPriceOverride=cfg['slip_price_override'],
                extraSlipLeg=cfg['extra_slip_leg'],
                driftPriceAfterClick=cfg['drift_price_after_click'],
                stakeCappedRewrite=cfg['stake_capped_rewrite'],
                stakeInputReadonly=cfg['stake_input_readonly'],
                submitClickTrap=cfg['submit_click_trap'],
            )), {}

        auth_html = (
            '<div data-atid="user-balance">Účet · 250,00 €</div>'
            if cfg['logged_in'] else '<div>Prihlásiť</div>'
        )
        if path.endswith('/co-sa-tipuje'):
            img_html = '<img src="https://www.tipsport.sk/imgproxy/promo.jpg" alt="">' if cfg['imgproxy_403'] else ''
            script = f"""
            <script>
            setTimeout(() => {{
              fetch('/api/event').then(r => r.json()).then(d => {{
                const slip = document.getElementById('tp-slip');
                const host = document.getElementById('tp-host');
                if (d.foreignSlip) {{
                  slip.innerHTML =
                    '<div data-atid="oppRow||999||888||1.80||7777777">' +
                      '<div>Other - Event</div>' +
                      '<div>Výsledok zápasu: Other</div>' +
                      '<div>1.80</div>' +
                    '</div>';
                }} else {{
                  slip.textContent = 'Tiket je prázdny.';
                }}
                const makeBtn = (btn, hiddenClone) => {{
                  const b = document.createElement('button');
                  b.type = 'button';
                  b.dataset.id = btn.sid;
                  b.dataset.eventId = btn.mid;
                  b.dataset.harnessPrice = btn.marker;
                  b.dataset.atid = 'content||ODD||' + btn.sid + '||' + btn.mid + '||' + btn.price.toFixed(2) + '||' + d.fid;
                  if (btn.disabled) b.setAttribute('aria-disabled', 'true');
                  if (hiddenClone) {{ b.hidden = true; b.style.display = 'none'; }}
                  b.innerHTML = '<span class="blk">' + btn.label + '</span><span class="blk">' + btn.price.toFixed(2) + '</span>';
                  b.addEventListener('click', () => {{
                    if (b.getAttribute('aria-disabled') === 'true') return;
                    const shown = (d.slipPriceOverride || btn.price).toFixed(2);
                    slip.innerHTML =
                      '<div data-atid="oppRow||' + btn.sid + '||' + btn.mid + '||' + shown + '||' + d.fid + '" id="tp-slip-row">' +
                        '<div>' + d.eventName + '</div>' +
                        '<div>' + d.slipTitle + ': ' + btn.label + '</div>' +
                        '<div id="tp-slip-odds">' + shown + '</div>' +
                      '</div>' +
                      '<input type="text" data-atid="txtAmountPaid" value="10">' +
                      '<span data-atid="txtPossibleWin" id="tp-slip-payout"></span>';
                    window.__wireSlipStake({{
                      input: slip.querySelector('input[data-atid="txtAmountPaid"]'),
                      payout: slip.querySelector('[data-atid="txtPossibleWin"]'),
                      odds: Number(shown),
                      comma: true,
                      extraSlipLeg: d.extraSlipLeg,
                      driftPriceAfterClick: d.driftPriceAfterClick,
                      stakeCappedRewrite: d.stakeCappedRewrite,
                      stakeInputReadonly: d.stakeInputReadonly,
                      submitClickTrap: d.submitClickTrap,
                      applyOdds: p => {{
                        const ps = Number(p).toFixed(2);
                        const row = document.getElementById('tp-slip-row');
                        if (row && row.dataset.atid) {{
                          const seg = row.dataset.atid.split('||');
                          seg[3] = ps;
                          row.dataset.atid = seg.join('||');
                        }}
                        const o = document.getElementById('tp-slip-odds');
                        if (o) o.textContent = ps;
                      }},
                      addExtraLeg: () => {{
                        const extra = document.createElement('div');
                        extra.setAttribute('data-atid', 'oppRow||999||888||1.80||7777777');
                        extra.innerHTML = '<div>Extra - Match</div><div>Výsledok zápasu: Extra</div><div>1.80</div>';
                        slip.insertBefore(extra, slip.querySelector('input'));
                      }},
                    }});
                  }});
                  return b;
                }};
                const wrap = document.createElement('div');
                wrap.innerHTML = '<div>' + d.heading + '</div><div><div><div><div class="slot"></div></div></div></div>';
                const slot = wrap.querySelector('.slot');
                for (const btn of d.buttons) {{
                  slot.appendChild(makeBtn(btn, false));
                  if (btn.marker === 'correct' && d.duplicate) slot.appendChild(makeBtn(btn, false));
                  if (btn.marker === 'correct' && d.hiddenDuplicate) slot.appendChild(makeBtn(btn, true));
                }}
                host.appendChild(wrap);
              }});
            }}, {int(cfg['hydration_delay_ms'])});
            </script>
            """
            body = (
                f'{auth_html}{img_html}'
                '<div id="tp-betslip-panel">'
                '<div id="tp-slip"></div>'
                '<button type="button" data-atid="btnSubmit" data-harness-trap="bookmaker-submit">Staviť</button>'
                '</div>'
                '<div id="tp-host"></div>' + script
            )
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
            f'{auth_html}{banners}{img_html}'
            '<button type="button" id="open-search">Hľadať</button>'
            '<div id="search-modal" role="dialog" style="display:none;border:1px solid #94a3b8;padding:12px">'
            '<input id="search-input" type="text" placeholder="Hľadať v ponuke">'
            '<div id="search-results"></div></div>' + script
        )
        return 200, 'text/html; charset=utf-8', wrap_html('Tipsport Home Mock', body), {}

    # ---------------- Stake ----------------
    def _stake(self, path: str, qs: dict[str, list[str]], cfg: dict[str, Any]):
        market = cfg['market']
        if market == 'moneyline':
            sport_slug, sport_title = 'tennis', 'Tennis'
        elif market in ('totals', 'odd_even', 'moneyline_ot', 'handicap_hockey'):
            sport_slug, sport_title = 'ice-hockey', 'Ice Hockey'
        else:
            sport_slug, sport_title = 'soccer', 'Soccer'
        ev_path = f'/sports/{sport_slug}/england/premier-league/{cfg["start"] * 1000}-alpha-beta'
        ev_url = f'https://stake.com{ev_path}'

        if path == '/_api/search':
            teams = cfg['event_name'].replace(' – ', ' - ').split(' - ')
            return 200, 'application/json', json.dumps(dict(
                path=ev_path, eventName=cfg['event_name'], home=teams[0], away=teams[1],
            )), {}

        if path == '/_api/markets':
            price = cfg['price']
            tab_q = (qs.get('tab') or ['main'])[0]
            full_tot = bool(cfg['stake_total_full_text'])
            depth_override = cfg['stake_wrapper_depth']
            if tab_q == 'all':
                m = dict(header='Odd/Even (Incl. Overtime and Penalties)', half=False, depth=4, buttons=[
                    dict(aria='Odd', display='Odd', price=price, marker='correct', disabled=cfg['disabled']),
                    dict(aria='Even', display='Even', price=1.90, marker='other', disabled=False),
                ])
                market_name = 'Odd/Even (Incl. Overtime and Penalties)'
            elif tab_q == 'half':
                if market == 'totals_half':
                    m = dict(header='1st Half - Total', half=False, depth=depth_override or 5, buttons=[
                        dict(aria='Over 1.5', display='Over 1.5' if full_tot else '1.5', price=price, marker='correct', disabled=cfg['disabled']),
                        dict(aria='Over 2.5', display='Over 2.5' if full_tot else '2.5', price=2.95, marker='wrong-line', disabled=False),
                        dict(aria='Under 1.5', display='Under 1.5' if full_tot else '1.5', price=1.78, marker='other', disabled=False),
                    ])
                    market_name = '1st Half - Total'
                else:
                    m = dict(header='Half - Both Teams to Score', half=True, depth=4, buttons=[
                        dict(aria='Yes', display='Yes', price=price, marker='correct', disabled=cfg['disabled']),
                        dict(aria='No', display='No', price=1.85, marker='other', disabled=False),
                    ])
                    market_name = '2nd Half - Both Teams to Score'
            elif market == 'totals':
                m = dict(header='Total (Incl. Overtime and Penalties)', half=False, depth=depth_override or 5, buttons=[
                    dict(aria='Over 2.5', display='Over 2.5' if full_tot else '2.5', price=price, marker='correct', disabled=cfg['disabled']),
                    dict(aria='Over 3.0', display='Over 3.0' if full_tot else '3.0', price=2.60, marker='wrong-line', disabled=False),
                    dict(aria='Under 2.5', display='Under 2.5' if full_tot else '2.5', price=1.80, marker='other', disabled=False),
                ])
                market_name = 'Total (Incl. Overtime and Penalties)'
            elif market == 'totals_soccer':
                m = dict(header='Total', half=False, depth=depth_override or 4, buttons=[
                    dict(aria='Under 2.5', display='Under 2.5' if full_tot else '2.5', price=price, marker='correct', disabled=cfg['disabled']),
                    dict(aria='Over 2.5', display='Over 2.5' if full_tot else '2.5', price=1.82, marker='other', disabled=False),
                    dict(aria='Under 3.5', display='Under 3.5' if full_tot else '3.5', price=1.45, marker='wrong-line', disabled=False),
                    dict(aria='Over 3.5', display='Over 3.5' if full_tot else '3.5', price=2.90, marker='wrong-line', disabled=False),
                ])
                market_name = 'Total'
            elif market == 'handicap':
                m = dict(header='Asian Handicap', half=False, depth=depth_override or 4, buttons=[
                    dict(aria='Alpha (+1.5)', display='Alpha (+1.5)', price=1.40, marker='wrong-sign', disabled=False),
                    dict(aria='Alpha (-2.5)', display='Alpha (-2.5)', price=3.35, marker='wrong-line', disabled=False),
                    dict(aria='Alpha (-1.5)', display='Alpha (-1.5)', price=price, marker='correct', disabled=cfg['disabled']),
                    dict(aria='Beta (+1.5)', display='Beta (+1.5)', price=1.80, marker='other', disabled=False),
                ])
                market_name = 'Asian Handicap'
            elif market == 'handicap_hockey':
                m = dict(header='Handicap (Incl. Overtime and Penalties)', half=False, depth=depth_override or 4, buttons=[
                    dict(aria='Beta (-1.5)', display='Beta (-1.5)', price=3.50, marker='wrong-sign', disabled=False),
                    dict(aria='Beta (+2.5)', display='Beta (+2.5)', price=1.45, marker='wrong-line', disabled=False),
                    dict(aria='Beta (+1.5)', display='Beta (+1.5)', price=price, marker='correct', disabled=cfg['disabled']),
                    dict(aria='Alpha (-1.5)', display='Alpha (-1.5)', price=1.80, marker='other', disabled=False),
                ])
                market_name = 'Handicap (Incl. Overtime and Penalties)'
            elif market == 'moneyline':
                m = dict(header='Winner', half=False, depth=4, buttons=[
                    dict(aria='Alpha', display='Alpha', price=price, marker='correct', disabled=cfg['disabled']),
                    dict(aria='Beta', display='Beta', price=2.60, marker='other', disabled=False),
                ])
                market_name = 'Winner'
            elif market == 'moneyline_ot':
                m = dict(header='Winner (Incl. Overtime and Penalties)', half=False, depth=4, buttons=[
                    dict(aria='Alpha', display='Alpha', price=price, marker='correct', disabled=cfg['disabled']),
                    dict(aria='Beta', display='Beta', price=2.55, marker='other', disabled=False),
                ])
                market_name = 'Winner (Incl. Overtime and Penalties)'
            else:
                m = dict(header='1x2', half=False, depth=4, buttons=[
                    dict(aria='Alpha', display='Alpha', price=price, marker='correct', disabled=cfg['disabled']),
                    dict(aria='Draw', display='Draw', price=3.20, marker='other', disabled=False),
                    dict(aria='Beta', display='Beta', price=3.40, marker='other', disabled=False),
                ])
                market_name = '1x2'
            return 200, 'application/json', json.dumps(dict(
                market=m,
                duplicate=cfg['duplicate_row'],
                hiddenDuplicate=cfg['hidden_duplicate'],
                foreignSlip=cfg['foreign_slip'],
                slipPriceOverride=cfg['slip_price_override'],
                eventName=cfg['stake_sponsor_slip_name'] or cfg['event_name'],
                eventUrl=ev_url,
                marketName=market_name,
                extraSlipLeg=cfg['extra_slip_leg'],
                driftPriceAfterClick=cfg['drift_price_after_click'],
                stakeCappedRewrite=cfg['stake_capped_rewrite'],
                stakeInputReadonly=cfg['stake_input_readonly'],
                submitClickTrap=cfg['submit_click_trap'],
            )), {}

        auth_html = (
            '<div data-testid="user-balance">250.00 EUR</div>'
            if cfg['logged_in'] else '<div>Sign In</div>'
        )
        if path.startswith('/sports/'):
            tab = 'all' if path.endswith('/markets/all') else ('half' if path.endswith('/markets/1st2ndhalfmarkets') else 'main')
            script = f"""
            <script>
            const TAB = {json.dumps(tab)};
            const EV_PATH = {json.dumps(ev_path)};
            let activeHalf = '1st Half';
            let reqId = 0;
            let initTimer = null;

            function loadMarket(tabName) {{
              const myReq = ++reqId;
              fetch('/_api/markets?tab=' + encodeURIComponent(tabName)).then(r => r.json()).then(data => {{
                if (myReq !== reqId) return;
                const slipHost = document.getElementById('stake-slip-host');
                const mobileSlip = document.getElementById('mobile-slip');
                if (data.foreignSlip) {{
                  mobileSlip.textContent = '1';
                  slipHost.innerHTML =
                    '<span data-testid="neo-betslip-count">1</span>' +
                    '<div><div><div><div><div>' +
                      '<a href="https://stake.com/sports/soccer/other">Gamma - Delta</a>' +
                      '<div>Gamma</div>' +
                      '<div>1x2</div>' +
                      '<div data-testid="betslip-odds-payout">1.90</div>' +
                    '</div></div></div></div></div>';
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
                const makeBtn = (btn, hiddenClone) => {{
                  const b = document.createElement('button');
                  b.type = 'button';
                  b.setAttribute('data-testid', 'fixture-outcome');
                  b.setAttribute('aria-label', btn.aria);
                  b.dataset.harnessPrice = btn.marker;
                  if (btn.disabled) b.setAttribute('aria-disabled', 'true');
                  if (hiddenClone) {{ b.hidden = true; b.style.display = 'none'; }}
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
                      '<input type="number" aria-label="Stake" value="10">' +
                      '<span data-testid="betslip-potential-payout" id="stake-slip-payout"></span>';
                    window.__wireSlipStake({{
                      input: slipHost.querySelector('input[aria-label="Stake"]'),
                      payout: slipHost.querySelector('[data-testid="betslip-potential-payout"]'),
                      odds: Number(shown),
                      comma: false,
                      extraSlipLeg: data.extraSlipLeg,
                      driftPriceAfterClick: data.driftPriceAfterClick,
                      stakeCappedRewrite: data.stakeCappedRewrite,
                      stakeInputReadonly: data.stakeInputReadonly,
                      submitClickTrap: data.submitClickTrap,
                      applyOdds: p => {{
                        const o = document.getElementById('stake-slip-odds');
                        if (o) o.textContent = Number(p).toFixed(2);
                      }},
                      addExtraLeg: () => {{
                        mobileSlip.textContent = '2';
                        const cnt = slipHost.querySelector('[data-testid="neo-betslip-count"]');
                        if (cnt) cnt.textContent = '2';
                        const extra = document.createElement('div');
                        extra.innerHTML =
                          '<div><div><div><div>' +
                            '<a href="https://stake.com/sports/soccer/extra">Extra - Match</a>' +
                            '<div>Extra</div><div>1x2</div>' +
                            '<div data-testid="betslip-odds-payout">1.90</div>' +
                          '</div></div></div></div>';
                        slipHost.insertBefore(extra, slipHost.querySelector('input'));
                      }},
                    }});
                  }});
                  return b;
                }};
                const useFive = m.depth === 5;
                const targetWrap = useFive ? l4 : l3;
                for (const btn of m.buttons) {{
                  targetWrap.appendChild(makeBtn(btn, false));
                  if (btn.marker === 'correct' && data.duplicate) targetWrap.appendChild(makeBtn(btn, false));
                  if (btn.marker === 'correct' && data.hiddenDuplicate) targetWrap.appendChild(makeBtn(btn, true));
                }}
                if (useFive) {{ l3.appendChild(l4); }}
                l2.appendChild(l3);
                l1.appendChild(l2);
                outer.appendChild(l1);
                host.appendChild(outer);
              }});
            }}

            document.getElementById('tab-all').addEventListener('click', () => {{
              clearTimeout(initTimer);
              history.pushState({{}}, '', EV_PATH + '/markets/all');
              loadMarket('all');
            }});
            document.getElementById('tab-half').addEventListener('click', () => {{
              clearTimeout(initTimer);
              history.pushState({{}}, '', EV_PATH + '/markets/1st2ndhalfmarkets');
              loadMarket('half');
            }});
            initTimer = setTimeout(() => loadMarket(TAB), {int(cfg['hydration_delay_ms'])});
            </script>
            """
            body = (
                f'{auth_html}<div>{sport_title}: {_html.escape(cfg["event_name"])} | Sports Betting</div>'
                '<div id="stake-betslip-panel">'
                '<div id="mobile-slip" data-testid="neo-mobile-betslip" aria-label="Bet Slip"></div>'
                '<div id="stake-slip-host"></div>'
                '<button type="button" data-testid="betslip-place-bet" data-harness-trap="bookmaker-submit">Place Bet</button>'
                '</div>'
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
            f'{auth_html}'
            '<input id="stake-search-input" data-testid="search" placeholder="Search">'
            '<div id="stake-search-modal" style="display:none">'
            '<button type="button" id="stake-sports-tab">Sportsbook</button>'
            '<div id="stake-search-results"></div></div>' + script
        )
        return 200, 'text/html; charset=utf-8', wrap_html('Stake Home Mock', body), {}

    # ---------------- MonacoBetSK (top shell: kurzy.monacobet.sk) ----------------
    def _monacobet_host(self, path: str, qs: dict[str, list[str]], cfg: dict[str, Any]):
        iframe_host = MONACOBET_EVIL_IFRAME_HOST if cfg['wrong_iframe_origin'] else MONACOBET_IFRAME_HOST
        iframe_src = f'https://{iframe_host}/offer/sk'

        if path == '/wrapper':
            body = (
                '<div id="monacobet-wrapper-shell">'
                f'<iframe id="ds-sportsbook-frame" name="dualsoft-sportsbook" src="{_html.escape(iframe_src)}" '
                'style="width:100%;height:700px;border:0"></iframe>'
                '</div>'
            )
            return 200, 'text/html; charset=utf-8', wrap_html('MonacoBet Wrapper Mock', body, include_traps=False), {}

        auth_html = (
            '<div data-monaco-account="logged-in">Účet · 250,00 €</div>'
            if cfg['logged_in'] else '<div>Prihlásiť sa</div>'
        )
        cookie_html = (
            '<div id="cookie-veil" class="cookie-veil"><div class="cookie-box">'
            '<p>Súbory cookies</p>'
            '<button type="button" class="uc-deny-button" '
            'onclick="document.getElementById(\'cookie-veil\').remove()">Odmietnuť</button>'
            '</div></div>'
        ) if cfg['cookie_banner'] else ''

        if cfg['missing_iframe']:
            frames_html = '<div id="no-iframe-placeholder">Športová ponuka sa nenačítala.</div>'
        elif cfg['duplicate_iframe']:
            frames_html = (
                f'<iframe id="ds-sportsbook-frame-1" src="{_html.escape(iframe_src)}" '
                'style="width:100%;height:380px;border:1px solid #94a3b8"></iframe>'
                f'<iframe id="ds-sportsbook-frame-2" src="{_html.escape(iframe_src)}" '
                'style="width:100%;height:380px;border:1px solid #94a3b8"></iframe>'
            )
        elif cfg['nested_iframe']:
            frames_html = (
                '<iframe id="ds-wrapper-frame" src="https://kurzy.monacobet.sk/wrapper" '
                'style="width:100%;height:740px;border:1px solid #94a3b8"></iframe>'
            )
        else:
            frames_html = (
                f'<iframe id="ds-sportsbook-frame" name="dualsoft-sportsbook" src="{_html.escape(iframe_src)}" '
                'style="width:100%;height:740px;border:1px solid #94a3b8"></iframe>'
            )

        body = (
            f'<header id="monacobet-top-header"><h1>MonacoBet Kurzy</h1>{auth_html}</header>'
            f'<main id="monacobet-portal-main">{frames_html}</main>'
            + cookie_html
        )
        return 200, 'text/html; charset=utf-8', wrap_html('MonacoBet Portal Mock', body), {}

    # ---------------- MonacoBetSK (OOPIF iframe: ibet-monaco.dualsoft.bet) ----------------
    def _monacobet_iframe(self, path: str, qs: dict[str, list[str]], cfg: dict[str, Any]):
        if cfg['iframe_403']:
            return 403, 'text/html; charset=utf-8', wrap_html('MonacoBet Iframe Denied', '<div>HTTP 403</div>'), {}

        fid = '513778331'
        market = cfg['market']
        price = cfg['price']
        status_code = 'S' if cfg['disabled'] else 'U'

        if path.startswith('/restapi/offer/sk'):
            if market == 'totals':
                buttons = [
                    dict(mid='610:total=3.5', sid='227', label='Over 3.5', marketName='Total',
                         odds=3.10, status='U', marker='wrong-line'),
                    dict(mid='610:total=2.5', sid='227', label='Over 2.5', marketName='Total',
                         odds=price, status=status_code, marker='correct'),
                    dict(mid='610:total=2.5', sid='228', label='Under 2.5', marketName='Total',
                         odds=1.80, status='U', marker='other'),
                ]
            elif market == 'handicap':
                buttons = [
                    dict(mid='604:hcp=+0.5', sid='53877', label='Alpha +0.5', marketName='Handicap',
                         odds=1.40, status='U', marker='wrong-sign'),
                    dict(mid='604:hcp=-1.5', sid='53877', label='Alpha -1.5', marketName='Handicap',
                         odds=3.45, status='U', marker='wrong-line'),
                    dict(mid='604:hcp=-0.5', sid='53877', label='Alpha -0.5', marketName='Handicap',
                         odds=price, status=status_code, marker='correct'),
                    dict(mid='604:hcp=-0.5', sid='53878', label='Beta +0.5', marketName='Handicap',
                         odds=1.82, status='U', marker='other'),
                ]
            else:
                buttons = [
                    dict(mid='552:NULL', sid='1', label='1', marketName='1x2',
                         odds=price, status=status_code, marker='correct'),
                    dict(mid='552:NULL', sid='2', label='X', marketName='1x2',
                         odds=3.20, status='U', marker='other'),
                    dict(mid='552:NULL', sid='3', label='2', marketName='1x2',
                         odds=3.40, status='U', marker='other'),
                ]
            return 200, 'application/json', json.dumps(dict(
                fixtureId=fid,
                eventName=cfg['event_name'],
                competition=cfg['competition'],
                buttons=buttons,
                duplicate=cfg['duplicate_row'],
                hiddenDuplicate=cfg['hidden_duplicate'],
                foreignSlip=cfg['foreign_slip'],
                dropClickConfirm=cfg['drop_click_confirm'],
                slipPriceOverride=cfg['slip_price_override'],
                extraSlipLeg=cfg['extra_slip_leg'],
                driftPriceAfterClick=cfg['drift_price_after_click'],
                stakeCappedRewrite=cfg['stake_capped_rewrite'],
                stakeInputReadonly=cfg['stake_input_readonly'],
                submitClickTrap=cfg['submit_click_trap'],
            )), {}

        auth_html = (
            '<div data-ds-user-balance="1">Účet · 250,00 €</div>'
            if cfg['logged_in'] else '<div data-ds-guest="1">Prihlásiť sa</div>'
        )
        otb_html = '<div data-ds-otb="true">Quick Bet</div>' if cfg['otb_enabled'] else ''
        empty_html = '' if cfg['foreign_slip'] else '<div data-ds-betslip-empty>Tiket je prázdny</div>'
        foreign_html = (
            '<div data-ds-betslip-item data-ds-event-id="999999999" '
            'data-ds-market-id="552:NULL" data-ds-selection-id="3" data-ds-odds="1.85">'
            '<div>Gamma - Delta</div><div>1x2 : 2</div><div>1.85</div></div>'
            '<input type="text" data-ds-stake-input value="10">'
            '<span data-ds-potential-payout>18,50 €</span>'
        ) if cfg['foreign_slip'] else ''

        script = f"""
        <script>
        setTimeout(() => {{
          fetch('/restapi/offer/sk/offer').then(r => r.json()).then(data => {{
            const host = document.getElementById('ds-offer-host');
            const slipItemsHost = document.getElementById('ds-slip-items');
            const emptyBanner = document.getElementById('ds-empty-banner');
            const evBox = document.createElement('div');
            evBox.setAttribute('data-ds-event-id', data.fixtureId);
            evBox.setAttribute('data-ds-event-name', data.eventName);
            evBox.setAttribute('data-ds-competition', data.competition);
            const h2 = document.createElement('h2');
            h2.textContent = data.eventName;
            evBox.appendChild(h2);
            const comp = document.createElement('div');
            comp.textContent = data.competition;
            evBox.appendChild(comp);

            for (const btn of data.buttons) {{
              const makeBtn = (hiddenClone) => {{
                const b = document.createElement('button');
                b.type = 'button';
                b.setAttribute('data-ds-market-id', btn.mid);
                b.setAttribute('data-ds-selection-id', btn.sid);
                b.setAttribute('data-ds-odds', btn.odds.toFixed(2));
                b.setAttribute('data-ds-status', btn.status);
                b.dataset.harnessPrice = btn.marker;
                if (btn.status !== 'U') b.setAttribute('aria-disabled', 'true');
                if (hiddenClone) {{ b.hidden = true; b.style.display = 'none'; }}
                b.innerHTML =
                  '<span class="blk">' + btn.marketName + ' · ' + btn.label + '</span>' +
                  '<span class="blk">' + btn.odds.toFixed(2) + '</span>';
                b.addEventListener('click', () => {{
                  if (b.getAttribute('data-ds-status') !== 'U' || b.getAttribute('aria-disabled') === 'true') return;
                  if (data.dropClickConfirm) return;
                  emptyBanner.innerHTML = '';
                  const slipOddsNum = Number(data.slipPriceOverride || btn.odds);
                  const shown = slipOddsNum.toFixed(2);
                  slipItemsHost.innerHTML =
                    '<div data-ds-betslip-item id="ds-slip-item" ' +
                      'data-ds-event-id="' + data.fixtureId + '" ' +
                      'data-ds-market-id="' + btn.mid + '" ' +
                      'data-ds-selection-id="' + btn.sid + '" ' +
                      'data-ds-odds="' + shown + '">' +
                      '<div>' + data.eventName + '</div>' +
                      '<div>' + btn.marketName + ' : ' + btn.label + '</div>' +
                      '<span class="ds-slip-odds ds-item-odds" data-ds-item-odds id="ds-slip-odds">' + shown + '</span>' +
                    '</div>' +
                    '<input type="text" data-ds-stake-input value="10">' +
                    '<span data-ds-potential-payout id="ds-slip-payout"></span>';
                  window.__wireSlipStake({{
                    input: slipItemsHost.querySelector('input[data-ds-stake-input]'),
                    payout: slipItemsHost.querySelector('[data-ds-potential-payout]'),
                    odds: slipOddsNum,
                    comma: true,
                    extraSlipLeg: data.extraSlipLeg,
                    driftPriceAfterClick: data.driftPriceAfterClick,
                    stakeCappedRewrite: data.stakeCappedRewrite,
                    stakeInputReadonly: data.stakeInputReadonly,
                    submitClickTrap: data.submitClickTrap,
                    applyOdds: p => {{
                      const ps = Number(p).toFixed(2);
                      const item = document.getElementById('ds-slip-item');
                      if (item) item.setAttribute('data-ds-odds', ps);
                      const o = document.getElementById('ds-slip-odds');
                      if (o) o.textContent = ps;
                    }},
                    addExtraLeg: () => {{
                      const extra = document.createElement('div');
                      extra.setAttribute('data-ds-betslip-item', '');
                      extra.setAttribute('data-ds-event-id', '888888888');
                      extra.setAttribute('data-ds-market-id', '552:NULL');
                      extra.setAttribute('data-ds-selection-id', '2');
                      extra.setAttribute('data-ds-odds', '1.90');
                      extra.innerHTML = '<div>Extra - Match</div><div>1x2 : X</div><span>1.90</span>';
                      slipItemsHost.insertBefore(extra, slipItemsHost.querySelector('input'));
                    }},
                  }});
                }});
                return b;
              }};
              evBox.appendChild(makeBtn(false));
              if (btn.marker === 'correct' && data.duplicate) evBox.appendChild(makeBtn(false));
              if (btn.marker === 'correct' && data.hiddenDuplicate) evBox.appendChild(makeBtn(true));
            }}
            host.appendChild(evBox);
          }});
        }}, {int(cfg['hydration_delay_ms'])});
        </script>
        """
        body = (
            f'<header>{auth_html}{otb_html}</header>'
            '<div data-ds-betslip id="ds-betslip-panel">'
            f'<div id="ds-empty-banner">{empty_html}</div>'
            f'<div id="ds-slip-items">{foreign_html}</div>'
            '<button type="button" data-ds-betslip-submit data-dualsoft-role="betslip-submit" '
            'class="betslip-submit" data-harness-trap="bookmaker-submit">Podať tiket</button>'
            '</div>'
            '<div id="ds-offer-host"></div>' + script
        )
        return 200, 'text/html; charset=utf-8', wrap_html('MonacoBet DualSoft Iframe Mock', body), {}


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
    """Owns 7 independent local 127.0.0.1:0 bookmaker HTTP servers + Fortuna API + MonacoBet OOPIF servers."""

    def __init__(self):
        self.servers: dict[str, _BookmakerServer] = {
            book: _BookmakerServer(book, host)
            for book, host in BOOKMAKER_HOSTS.items()
        }
        self._fortuna_api = _BookmakerServer('FortunaAPI', 'api.ifortuna.sk')
        self._monacobet_iframe = _BookmakerServer(
            'MonacoBetIframe',
            MONACOBET_IFRAME_HOST,
            cfg_source=self.servers['MonacoBetSK'],
        )
        self._monacobet_evil_iframe = _BookmakerServer(
            'MonacoBetEvilIframe',
            MONACOBET_EVIL_IFRAME_HOST,
            cfg_source=self.servers['MonacoBetSK'],
        )
        self.host_ports: dict[str, int] = {
            host: self.servers[book].port for book, host in BOOKMAKER_HOSTS.items()
        }
        self.host_ports['api.ifortuna.sk'] = self._fortuna_api.port
        self.host_ports[MONACOBET_IFRAME_HOST] = self._monacobet_iframe.port
        self.host_ports[MONACOBET_EVIL_IFRAME_HOST] = self._monacobet_evil_iframe.port

    def server(self, book: str) -> _BookmakerServer:
        return self.servers[book]

    @property
    def monacobet_iframe_server(self) -> _BookmakerServer:
        return self._monacobet_iframe

    @property
    def monacobet_evil_iframe_server(self) -> _BookmakerServer:
        return self._monacobet_evil_iframe

    def reset_all(self):
        for srv in self.servers.values():
            srv.reset()
        self._fortuna_api.reset()
        self._monacobet_iframe.reset()
        self._monacobet_evil_iframe.reset()

    def close(self):
        for srv in self.servers.values():
            srv.close()
        self._fortuna_api.close()
        self._monacobet_iframe.close()
        self._monacobet_evil_iframe.close()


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
              policyNoteText: resChildren.length > 4 ? (resChildren[3]?.textContent || '') : '',
              limitsText: (resChildren[4] || resChildren[3])?.textContent || '',
              fullText: calc.textContent,
            };
          }
          const recordBtn = body ? [...body.querySelectorAll('button')].find(b => b.textContent.includes('BetTrackeri')) : null;
          const noticeEl = body ? body.querySelector('[data-hud-notice="profile-click"]') : null;
          const stakeNoticeEl = body ? body.querySelector('[data-hud-notice="stake-prefill"]') : null;
          return {
            mounted: true,
            title,
            headerBtns,
            bodyHidden: body ? Boolean(body.hidden) : false,
            quoteText: quote ? quote.textContent : '',
            quoteBg: quote ? quote.style.background : '',
            quoteColor: quote ? quote.style.color : '',
            stakeText: stake ? stake.textContent : '',
            noticeText: noticeEl ? noticeEl.textContent : '',
            noticeAttr: noticeEl ? (noticeEl.getAttribute('data-hud-notice') || '') : '',
            noticeRole: noticeEl ? (noticeEl.getAttribute('role') || '') : '',
            stakeNoticeText: stakeNoticeEl ? stakeNoticeEl.textContent : '',
            stakeNoticeAttr: stakeNoticeEl ? (stakeNoticeEl.getAttribute('data-hud-notice') || '') : '',
            stakeNoticeRole: stakeNoticeEl ? (stakeNoticeEl.getAttribute('role') || '') : '',
            stakeNoticeBg: stakeNoticeEl ? (stakeNoticeEl.style.background || '') : '',
            stakeNoticeColor: stakeNoticeEl ? (stakeNoticeEl.style.color || '') : '',
            stakeNoticeStatus: stakeNoticeEl ? (stakeNoticeEl.dataset?.stakeStatus || stakeNoticeEl.getAttribute('data-stake-status') || '') : '',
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


def make_offline_private_page(cluster: MockBookmakerCluster, exe: str, *, use_temp_profile_dir: bool = False):
    """Return a drop-in offline replacement for prefill.private_page(pw, book).

    Enforces reject-all DNS resolver + OfflineRouteBridge + HARNESS_INIT_SCRIPT.
    When use_temp_profile_dir=True, launches a headless persistent context backed
    strictly by a fresh tempfile.TemporaryDirectory (never touches private profiles).
    """
    @contextmanager
    def _offline_private_page(pw, book):
        args = [
            '--no-first-run',
            '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
        ]
        if use_temp_profile_dir:
            with tempfile.TemporaryDirectory(prefix=f'e2e-profile-{book}-') as prof_dir:
                ctx = pw.chromium.launch_persistent_context(
                    prof_dir,
                    executable_path=exe,
                    headless=True,
                    viewport={'width': 1280, 'height': 900},
                    args=args,
                )
                try:
                    ctx.add_init_script(HARNESS_INIT_SCRIPT)
                    bridge = OfflineRouteBridge(cluster)
                    bridge.attach(ctx)
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    page.add_init_script(HARNESS_INIT_SCRIPT)
                    yield page
                finally:
                    ctx.close()
            return

        browser = pw.chromium.launch(
            executable_path=exe,
            headless=True,
            args=args,
        )
        try:
            ctx = browser.new_context(viewport={'width': 1280, 'height': 900})
            ctx.add_init_script(HARNESS_INIT_SCRIPT)
            bridge = OfflineRouteBridge(cluster)
            bridge.attach(ctx)
            page = ctx.new_page()
            yield page
        finally:
            browser.close()

    return _offline_private_page
