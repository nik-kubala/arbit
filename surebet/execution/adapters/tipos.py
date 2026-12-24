"""Tipos Betsys: offline Playwright and preparation-only CDP. Never submit, cancel or log out."""
import json
import math
import re
from dataclasses import replace

from ..adapter import CancelTicketRequest, TicketStatusRequest
from ..journal import LiveExecutionForbiddenError
from ..readers.models import LedgerCreditProof, TicketIdCancelledProof, parse_eur_cents, parse_odds_decimal
from ..readers.selectors import TIPOS_SELECTORS as S
from ..state_machine import assert_offline_only
from ..storno import evaluate_storno_window
from .base import (ActiveSelectorMap, AdapterPrepareStatus, AnomalyCode, BaseBrowserExecutionAdapter,
                   SessionHealthResult, SessionHealthStatus, StornoResult, StornoStatus, _SUBMIT_TRAP_LABEL_RE,
                   _clean_ticket_id, _is_ledger_debit_row, _is_unsafe_control, _norm_ci, _resolve_expected_refund_cents)
from .driver import ActiveCdpElement, ActiveCdpPageDriver, BrowserDriverError, PlaywrightPageDriver

_EVENT = re.compile(r'https://tipkurz\.etipos\.sk/zapas/([0-9]+)c[a-zA-Z0-9]+')
_COOKIE = '#CybotCookiebotDialog button#CybotCookiebotDialogBodyButtonDecline[type="button"]'
_RATE = '.event-detail-page .event-detail-content div.rate-btn[data-test-role="rate"]'
_DETAIL = '[data-test-role="ticket-receipt"]'
_BALANCE = '[data-test-role="user-balance"]'
TIPOS_ACTIVE_SELECTORS = ActiveSelectorMap(
    bookmaker='Tipos', dom_source='Offline: tools/e2e/mock_bookmakers.py + readers/fixtures/bookmaker_pages.py',
    balance_display=(_BALANCE,),
    logged_out_indicators=(
        '[data-test-role="login"]',
        '[data-test-role="guest"]',
        'a.top-row__login-btn[data-target="header__login-form__container"]',
        'a[data-target="header__login-form__container"]',
    ),
    guest_text_markers=('Prihlásiť', 'Prihlásiť sa', 'Platnosť prihlásenia vypršala'),
    selection_candidates=(_RATE,), betslip_wrapper=S.betslip_wrapper, betslip_leg=S.betslip_leg,
    betslip_selection=S.betslip_selection, betslip_match=S.betslip_match, betslip_odds=S.betslip_odds,
    betslip_suspended=S.betslip_suspended, betslip_empty_markers=S.betslip_empty_markers,
    betslip_empty_texts=S.betslip_empty_texts, require_empty_marker_before_pick=True,
    betslip_remove_marker=('[data-test-role="tips__remove"]', 'i.remove-link'),
    betslip_count=S.betslip_count, betslip_stake_input=S.betslip_stake_input,
    betslip_payout=S.betslip_payout, stake_cap_banner=S.stake_cap_banner,
    submit_button=('button[type="button"][data-test-role="summary__submit"]', 'button[data-test-role="summary__submit"]', 'button[data-test-role="ticket-submit"]'),
    ticket_receipt=(_DETAIL,), open_ticket_row=(_DETAIL,), storno_countdown=(','.join(S.storno_countdown),),
    storno_button=('button[type="button"][data-test-role="ticket__storno"]',),
    ledger_credit_row=('[data-test-role="ledger__credit-row"]',),
    unsafe_action_selectors=(*S.unsafe_action_selectors, '[data-test-role="ticket-submit"]', '[data-test-role="logout"]'),
)


def _text(root, selector):
    els = root.query_all(selector)
    return els[0].inner_text().strip() if len(els) == 1 and els[0].is_visible() else None


def _timestamp(value):
    return float(value) if re.fullmatch(r'[0-9]{1,12}(?:\.[0-9]+)?', value or '') else 0


def _positive_time(value):
    return type(value) in (float, int) and value > 0 and math.isfinite(value)


def _eur(text):
    return parse_eur_cents(text) if re.fullmatch(r'[0-9]+(?:[.,][0-9]{2})?\s*(?:€|EUR)', text or '') else None


def _evaluate(el, expression, arg=None):
    if isinstance(el, ActiveCdpElement):
        return el._call_on_remote('function(arg){return (' + expression + ')(this,arg)}', [{'value': arg}])
    from playwright.sync_api import Error
    try:
        return el._locator.evaluate(expression, arg, timeout=500)
    except Error:
        return None


_JS_UNSUPPORTED = object()


def _eval_page_js(driver, expression, arg=None):
    if not isinstance(driver, ActiveCdpPageDriver):
        return _JS_UNSUPPORTED
    expr = f'({expression})({json.dumps(arg)})' if arg is not None else f'({expression})()'
    res = driver._send('Runtime.evaluate', {'expression': expr, 'returnByValue': True})
    if not isinstance(res, dict) or 'result' not in res:
        return _JS_UNSUPPORTED
    if res.get('exceptionDetails'):
        raise BrowserDriverError('Runtime.evaluate failed')
    result_obj = res.get('result')
    if not isinstance(result_obj, dict):
        return _JS_UNSUPPORTED
    return result_obj.get('value')


def _norm_dash(text):
    return _norm_ci(re.sub(r'[–—]', '-', text or ''))


def _rate_parts(el):
    lines = [ln.strip() for ln in (el.inner_text() or '').splitlines() if ln.strip()]
    return (lines[0], lines[1]) if len(lines) == 2 else (None, None)


_FIBER_WALK_JS = '''function walkFiber(el, pred) {
  const f = Object.keys(el).filter(k => /^__react(Fiber|InternalInstance)\\$/.test(k));
  if (f.length !== 1) return null;
  let fiber = el[f[0]];
  for (let i = 0; fiber && i < 16; i++, fiber = fiber.return) {
    const val = pred(fiber.memoizedProps);
    if (val !== undefined) return val;
  }
  return null;
}'''

_IS_VIS_JS = '''function isVis(el) {
  if (!el || el.hasAttribute('hidden')) return false;
  const cs = getComputedStyle(el);
  if (cs.display === 'none' || cs.visibility === 'hidden' || cs.visibility === 'collapse' || cs.opacity === '0') return false;
  const r = el.getBoundingClientRect();
  return Boolean(r && r.width > 0 && r.height > 0);
}'''

_UNIQUE_TEXT_JS = '''function uniqueText(root, sel) {
  const els = root.querySelectorAll(sel);
  return els.length === 1 && isVis(els[0]) ? els[0].innerText.trim() : null;
}'''

_SCAN_VISIBLE_RATES_JS = '''(arg, pinned) => {
  ''' + _FIBER_WALK_JS + '''
  ''' + _IS_VIS_JS + '''
  const keyRe = new RegExp('^(?:' + arg.pattern + ')$');
  const els = pinned ? [pinned] : document.querySelectorAll(arg.rate_sel);
  const matches = [];
  for (let idx = 0; idx < els.length; idx++) {
    const e = els[idx];
    if (pinned && (!e.isConnected || !e.matches(arg.rate_sel) || e.closest('form,button,a'))) continue;
    const key = walkFiber(e, mp => mp?.oddKey != null ? mp.oddKey : undefined);
    if (typeof key !== 'string' || !keyRe.test(key) || !isVis(e)) continue;
    let bad = null;
    const tips = e.querySelectorAll('[id^="tooltip_eventDetail_"]');
    if (tips.length > 1 || (tips.length === 1 && tips[0].id !== 'tooltip_eventDetail_' + key)) bad = 'tooltip';
    const oddObj = walkFiber(e, mp => {
      for (const field of ['odd', 'odd1', 'oddX', 'odd2']) {
        const o = mp?.[field];
        if (o && typeof o === 'object' && o.key === key) return o;
      }
      return undefined;
    });
    if (bad === null && oddObj && oddObj.isSuspended != null && oddObj.isSuspended !== false) bad = 'suspended';
    let block = e.parentElement;
    while (block && !block.querySelector('.game-label-wrapper') && !block.matches('.event-detail-content')) {
      block = block.parentElement;
    }
    let hdr_text = null;
    if (block && block.querySelector('.game-label-wrapper')) {
      const glws = block.querySelectorAll('.game-label-wrapper');
      if (glws.length !== 1) {
        if (bad === null) bad = 'market_ambiguous';
      } else {
        hdr_text = glws[0].innerText ?? glws[0].textContent ?? '';
      }
    } else if (e.parentElement && e.parentElement.firstElementChild) {
      hdr_text = e.parentElement.firstElementChild.innerText ?? e.parentElement.firstElementChild.textContent ?? '';
    }
    const raw = e.innerText ?? e.textContent ?? '';
    const lines = raw.split(/\\r?\\n/).map(s => s.trim()).filter(Boolean);
    matches.push({
      idx,
      key,
      bad,
      selectable: e.classList.contains('selectable'),
      hdr_text,
      odd_name: (oddObj && typeof oddObj.name === 'string') ? oddObj.name : null,
      label_text: lines.length === 2 ? lines[0] : null,
      odds_text: lines.length === 2 ? lines[1] : null,
    });
  }
  if (pinned) {
    ''' + _UNIQUE_TEXT_JS + '''
    return { matches, title: uniqueText(document, '.event-detail-title') };
  }
  return { matches };
}'''

_READ_GROUP_TABS_META_JS = '''(arg) => {
  ''' + _IS_VIS_JS + '''
  let tabs = document.querySelectorAll(arg.tab_sel);
  if (!tabs.length) tabs = document.querySelectorAll(arg.fallback_sel);
  const out = [];
  for (let idx = 0; idx < tabs.length; idx++) {
    const tab = tabs[idx];
    const cls = tab.getAttribute('class') || '';
    const parts = cls.trim() ? cls.trim().split(/\\s+/) : [];
    out.push({
      idx,
      data_id: tab.hasAttribute('data-id') ? tab.getAttribute('data-id') : null,
      text: tab.innerText ?? tab.textContent ?? '',
      aria_label: tab.hasAttribute('aria-label') ? tab.getAttribute('aria-label') : null,
      selected: parts.includes('selected'),
      visible: isVis(tab),
      unsafe_trap: tab.hasAttribute('data-harness-trap'),
      unsafe_action: tab.hasAttribute('data-unsafe-action'),
      type_attr: tab.hasAttribute('type') ? tab.getAttribute('type') : null,
    });
  }
  return out;
}'''

_TAB_SELECTED_AND_RATES_JS = '''(arg) => {
  let tabs = document.querySelectorAll(arg.tab_sel);
  if (!tabs.length) tabs = document.querySelectorAll(arg.fallback_sel);
  const matching = [];
  for (let i = 0; i < tabs.length; i++) {
    const tab = tabs[i];
    const did = tab.hasAttribute('data-id') ? tab.getAttribute('data-id') : null;
    if (arg.tab_id !== null && did !== arg.tab_id) continue;
    const cls = tab.getAttribute('class') || '';
    const parts = cls.trim() ? cls.trim().split(/\\s+/) : [];
    matching.push({
      text: tab.innerText ?? tab.textContent ?? '',
      selected: parts.includes('selected'),
    });
  }
  return {
    rates_loaded: document.querySelectorAll(arg.rate_sel).length > 0,
    tabs: matching,
  };
}'''


_TAB_CONTAINER_SEL = '.event-detail-tabs [data-test-role="game-group-tabs__item"]'
_TAB_FALLBACK_SEL = '[data-test-role="game-group-tabs__item"]'
_MAX_GROUP_TABS = 6
_UNSAFE_TAB_KW_RE = re.compile(
    r'prihl[aá]s|odhl[aá]s|tiket|vklad|poda[tť]|storno|zru[sš]|cashout|logout|login|submit',
    re.IGNORECASE,
)
_TAB_KEYWORD_RULES = (
    (('handicap', 'ázijský', 'azijsky'), ('handicap',)),
    (('set',), ('set',)),
    (('polčas', 'polcas', 'pol.'), ('polčas', 'polcas')),
    (('tretin',), ('tretin',)),
    (('štvrtin', 'stvrtin'), ('štvrtin', 'stvrtin')),
    (('gól', 'gol', 'btts', 'oba tímy', 'oba timy'), ('góly', 'goly', 'gól', 'gol')),
    (('bod',), ('body', 'počet bodov', 'pocet bodov')),
    (('roh',), ('rohy',)),
    (('kart',), ('karty',)),
)
_TAB_FALLBACK_KEYWORDS = ('všetky', 'všetko', 'vsetky', 'vsetko')
_TIM_LINE_RE = re.compile(
    r'^t[ií]m\s+([12])(?:\s*\(\s*([+-]?[0-9]+(?:[.,][0-9]+)?)\s*\)|\s+([+-]?[0-9]+(?:[.,][0-9]+)?))$',
    re.IGNORECASE,
)


def _expand_decimal_variants(labels):
    expanded = set()
    for lbl in labels:
        expanded.add(lbl)
        expanded.add(re.sub(r'(?<=[0-9])\.(?=[0-9])', ',', lbl))
        expanded.add(re.sub(r'(?<=[0-9]),(?=[0-9])', '.', lbl))
    return expanded


def _build_allowed_labels(selection, event_name):
    sel_norm = _norm_ci(selection)
    labels = {sel_norm}
    teams = re.sub(r'[–—]', '-', event_name or '').split(' - ')
    if len(teams) == 2:
        home_norm = _norm_ci(teams[0])
        away_norm = _norm_ci(teams[1])
        if selection in ('1', '2', 'X', '0'):
            labels.add(_norm_ci({'1': teams[0].strip(), '2': teams[1].strip(), 'X': 'Remíza', '0': 'Remíza'}[selection]))
        if home_norm and away_norm:
            team_map = {'1': home_norm, '2': away_norm}
            tim_match = _TIM_LINE_RE.fullmatch(sel_norm)
            if tim_match:
                idx = tim_match.group(1)
                line = tim_match.group(2) or tim_match.group(3)
                for base in (f'tím {idx}', team_map[idx]):
                    labels.add(f'{base} ({line})')
                    labels.add(f'{base} {line}')
            else:
                for idx, team_norm in team_map.items():
                    pat = rf'^{re.escape(team_norm)}(?:\s*\(\s*([+-]?[0-9]+(?:[.,][0-9]+)?)\s*\)|\s+([+-]?[0-9]+(?:[.,][0-9]+)?))$'
                    team_match = re.fullmatch(pat, sel_norm)
                    if team_match:
                        line = team_match.group(1) or team_match.group(2)
                        for base in (f'tím {idx}', team_norm):
                            labels.add(f'{base} ({line})')
                            labels.add(f'{base} {line}')
                        break
    return _expand_decimal_variants(labels)


def _tab_meta_is_safe(meta):
    if meta.get('unsafe_trap') or meta.get('unsafe_action'):
        return False
    el_type = (meta.get('type_attr') or '').strip().lower()
    if el_type == 'submit':
        return False
    aria = _norm_ci(meta.get('aria_label'))
    tab_text = _norm_ci(meta.get('text'))
    if not tab_text:
        return False
    if _UNSAFE_TAB_KW_RE.search(tab_text) or _SUBMIT_TRAP_LABEL_RE.fullmatch(tab_text):
        return False
    if aria and (_UNSAFE_TAB_KW_RE.search(aria) or _SUBMIT_TRAP_LABEL_RE.fullmatch(aria)):
        return False
    return True


def _tab_is_safe(tab):
    if _is_unsafe_control(tab):
        return False
    tab_text = _norm_ci(tab.inner_text())
    aria = _norm_ci(tab.get_attribute('aria-label'))
    if not tab_text:
        return False
    if _UNSAFE_TAB_KW_RE.search(tab_text) or _SUBMIT_TRAP_LABEL_RE.fullmatch(tab_text):
        return False
    if aria and (_UNSAFE_TAB_KW_RE.search(aria) or _SUBMIT_TRAP_LABEL_RE.fullmatch(aria)):
        return False
    return True


def _tab_has_selected_class(tab):
    return 'selected' in (tab.get_attribute('class') or '').split()


def _tab_click_target(tab, tab_text):
    query_all = getattr(tab, 'query_all', None)
    if callable(query_all):
        try:
            children = [c for c in query_all('div') if c.is_visible()]
            if (len(children) == 1
                    and _norm_ci(children[0].inner_text()) == tab_text
                    and _tab_is_safe(children[0])):
                return children[0]
        except BrowserDriverError:
            pass
    return tab


def _tab_rank(market_norm, tab_text, dom_index):
    if tab_text == market_norm or (len(tab_text) >= 2 and tab_text in market_norm):
        return (0, 0, dom_index)
    for m_kws, t_kws in _TAB_KEYWORD_RULES:
        if any(k in market_norm for k in m_kws) and any(k in tab_text for k in t_kws):
            return (1, 0, dom_index)
    if any(k in tab_text for k in _TAB_FALLBACK_KEYWORDS):
        return (1, 1, dom_index)
    return (2, 0, dom_index)


class _TiposPreparation(BaseBrowserExecutionAdapter):
    BOOKMAKER = 'Tipos'
    _event_pattern = _EVENT
    _ALLOW_TAB_SWITCH = True

    def _wrapper(self):
        # Same affirmative OTB-off requirement as tools/prefill.js, even when logged in.
        # Live Tipos mounts ticketWrapper on fiber depth >= 1 and holds multiple tickets (e.g. 5).
        probe = '''() => {
          const roots = document.querySelectorAll('.ticket-main-wrapper');
          if (roots.length !== 1) return null;
          ''' + _FIBER_WALK_JS + '''
          const w = walkFiber(roots[0], mp => mp?.ticketWrapper != null ? mp.ticketWrapper : undefined);
          if (!w || w.activeTicketIndex !== 0 || !Array.isArray(w.tickets) || w.tickets.length < 1) return null;
          if (!w.tickets.every(t => t && typeof t.isLoggedUser === 'boolean'
              && typeof t.isOTBSettingSet === 'boolean' && Array.isArray(t.selections))) return null;
          const allLogged = w.tickets.every(t => t.isLoggedUser === true);
          const allGuest = w.tickets.every(t => t.isLoggedUser === false);
          if (!allLogged && !allGuest) return null;
          const anyOtb = !w.tickets.every(t => t.isOTBSettingSet === false);
          const keys = [];
          for (const t of w.tickets) {
            for (const s of t.selections) {
              if (!s || typeof s !== 'object') { keys.push(null); continue; }
              if (typeof s.key === 'string' && s.key) { keys.push(s.key); continue; }
              const errsOk = Array.isArray(s.errors) ? s.errors.length === 0 : s.errors == null;
              if (s.id != null && s.gameId != null && s.fixtureId != null && errsOk) {
                keys.push(['live', String(s.fixtureId), String(s.gameId), String(s.id)]);
              } else {
                keys.push(null);
              }
            }
          }
          return [allLogged, anyOtb, keys];
        }'''
        result = _eval_page_js(self.driver, probe)
        if result is not _JS_UNSUPPORTED:
            return result
        roots = self.driver.query_all('.ticket-main-wrapper')
        return _evaluate(roots[0], probe) if len(roots) == 1 else None

    @staticmethod
    def _wrapper_selection_matches(keys, target_key, event_id, selection_id):
        if not isinstance(keys, list) or len(keys) != 1:
            return False
        entry = keys[0]
        if isinstance(entry, str):
            return entry == target_key
        if (isinstance(entry, list) and len(entry) == 4 and entry[0] == 'live'
                and all(isinstance(x, str) and x for x in entry[1:])):
            fid, gid, sid = entry[1], entry[2], entry[3]
            return (fid == str(event_id) and sid == str(selection_id)
                    and target_key.startswith(f'{fid}-0-{gid}-')
                    and target_key.endswith(f'_{sid}'))
        return False

    def _detect_bookmaker_logged_out(self, body_raw):
        if 'logout-rg' in (self.driver.url or '').lower():
            return 'tipos_logout_rg'
        wrapper = self._wrapper()
        if wrapper and wrapper[0] is False:
            return 'tipos_guest'

    def _on_event(self):
        url = self.driver.url
        if self._ALLOW_TAB_SWITCH and isinstance(url, str):
            url = re.sub(r'\?gameGroup=[0-9]+$', '', url)
        current = self._event_pattern.fullmatch(url)
        return bool(current and current[1] == self._event_id)

    def _cookie_visible(self):
        return [e for e in self.driver.query_all('#CybotCookiebotDialog') if e.is_visible()]

    @staticmethod
    def _key(leg):
        return leg.match_url, leg.market_id, leg.selection_id, leg.market, leg.selection

    def _check_identity(self, leg):
        if self._on_event() and self._prepared_key == self._key(leg):
            return leg
        return replace(leg, ready=False, status=AdapterPrepareStatus.SELECTION_AMBIGUOUS,
                       selection_open=False, betslip_verified=False, reason='tipos_identity_changed')

    def _locate_stake_input(self):
        selector, field, error = super()._locate_stake_input()
        if field and (not self._on_event() or field.get_attribute('readonly') is not None
                      or (field.get_attribute('type') or 'text').lower() not in ('text', 'number', 'tel')):
            return selector, None, 'unsafe_stake_input'
        return selector, field, error

    def clear_betslip(self, **kwargs):
        return self._is_betslip_clean_empty()[0]

    def _is_betslip_clean_empty(self):
        w = self._wrapper()
        if not w or w[0] is not True or w[1] is not False or w[2]:
            return False, 'unsafe_ticket_wrapper'
        return super()._is_betslip_clean_empty()

    def _query_group_tabs(self):
        return self.driver.query_all(_TAB_CONTAINER_SEL) or self.driver.query_all(_TAB_FALLBACK_SEL)

    def _read_group_tabs_meta(self):
        meta = _eval_page_js(
            self.driver,
            _READ_GROUP_TABS_META_JS,
            {'tab_sel': _TAB_CONTAINER_SEL, 'fallback_sel': _TAB_FALLBACK_SEL},
        )
        if meta is _JS_UNSUPPORTED or not isinstance(meta, list):
            return _JS_UNSUPPORTED
        return meta

    def _find_group_tab(self, tab_id, tab_text):
        meta = self._read_group_tabs_meta()
        if meta is not _JS_UNSUPPORTED:
            matched_idxs = [
                m['idx'] for m in meta
                if isinstance(m, dict)
                and _norm_ci(m.get('text')) == tab_text
                and (tab_id is None or m.get('data_id') == tab_id)
                and isinstance(m.get('idx'), int) and not isinstance(m.get('idx'), bool)
            ]
            if len(matched_idxs) != 1:
                return None
            tabs = self._query_group_tabs()
            idx = matched_idxs[0]
            if 0 <= idx < len(tabs):
                tab = tabs[idx]
                if (_norm_ci(tab.inner_text()) == tab_text
                        and (tab_id is None or tab.get_attribute('data-id') == tab_id)):
                    return tab
            return None
        matches = []
        for tab in self._query_group_tabs():
            if _norm_ci(tab.inner_text()) != tab_text:
                continue
            if tab_id is not None and tab.get_attribute('data-id') != tab_id:
                continue
            matches.append(tab)
        return matches[0] if len(matches) == 1 else None

    def _tab_is_selected(self, tab_id, tab_text):
        tab = self._find_group_tab(tab_id, tab_text)
        return bool(tab is not None and _tab_has_selected_class(tab))

    def _poll_tab_selected_and_rates(self, tab_id, tab_text):
        res = _eval_page_js(
            self.driver,
            _TAB_SELECTED_AND_RATES_JS,
            {
                'tab_sel': _TAB_CONTAINER_SEL,
                'fallback_sel': _TAB_FALLBACK_SEL,
                'rate_sel': _RATE,
                'tab_id': tab_id,
            },
        )
        if res is _JS_UNSUPPORTED or not isinstance(res, dict) or not isinstance(res.get('tabs'), list):
            return _JS_UNSUPPORTED
        if not res.get('rates_loaded'):
            return False
        matched = [
            t for t in res['tabs']
            if isinstance(t, dict) and _norm_ci(t.get('text')) == tab_text
        ]
        return len(matched) == 1 and matched[0].get('selected') is True

    def _selection_not_found_meta(self):
        trace = getattr(self, '_last_tab_trace', None)
        if not trace:
            return None
        return {'tab_trace': list(trace)}

    @staticmethod
    def _trace_entry(*, tab_id, tab_idx, step, reason=None, cy=None):
        entry = {
            'tab_id': str(tab_id)[:32] if isinstance(tab_id, str) and re.fullmatch(r'[A-Za-z0-9_-]+', tab_id) else None,
            'tab_idx': int(tab_idx) if isinstance(tab_idx, int) and not isinstance(tab_idx, bool) else None,
            'step': step if step in ('no_tabs', 'prepare_err', 'click_err', 'timeout', 'scanned', 'rejected', 'skipped_pre') else 'scanned',
        }
        if isinstance(reason, str) and reason:
            safe_r = re.sub(r'[^A-Za-z0-9_.:-]+', '_', reason)[:48]
            if safe_r:
                entry['reason'] = safe_r
        if isinstance(cy, (int, float)) and not isinstance(cy, bool):
            entry['cy'] = int(cy)
        return entry

    def _scan_visible_rates(self, *, market, selection, market_id, selection_id, title, allowed_labels):
        self._scan_rejected = False
        self._last_scan_reject_reason = None
        self._target = None
        key_pattern = rf'{self._event_id}-0-[0-9]+(?:d{market_id})?-{market_id}_{selection_id}'
        key_re = re.compile(key_pattern)
        candidates = []
        matched_targets = []

        # Single-JS V8 scan fast path on ActiveCdpPageDriver (exact Python fallback otherwise).
        fast = _eval_page_js(
            self.driver,
            _SCAN_VISIBLE_RATES_JS,
            {'rate_sel': _RATE, 'pattern': key_pattern},
        )
        if fast is not _JS_UNSUPPORTED and isinstance(fast, dict) and isinstance(fast.get('matches'), list):
            market_norm = _norm_ci(market)
            valid_entries = []
            for entry in fast['matches']:
                if not isinstance(entry, dict):
                    continue
                key = entry.get('key')
                if not isinstance(key, str) or not key_re.fullmatch(key):
                    continue
                bad = entry.get('bad')
                label_text = entry.get('label_text')
                odds_text = entry.get('odds_text')
                odd_name = entry.get('odd_name')
                hdr_text = entry.get('hdr_text')
                reject_reason = None
                if bad is not None:
                    reject_reason = str(bad)
                elif entry.get('selectable') is not True:
                    reject_reason = 'not_selectable'
                elif _norm_ci(hdr_text) != market_norm:
                    reject_reason = 'market_match'
                elif not label_text or _norm_ci(label_text) not in allowed_labels:
                    reject_reason = 'label_mismatch'
                elif odd_name is not None and _norm_ci(odd_name) != _norm_ci(label_text):
                    reject_reason = 'odd_name'
                elif not parse_odds_decimal(odds_text):
                    reject_reason = 'odds'
                if reject_reason is not None:
                    self._scan_rejected = True
                    self._last_scan_reject_reason = reject_reason
                    self._target = None
                    return []
                idx = entry.get('idx')
                if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0:
                    self._scan_rejected = True
                    self._last_scan_reject_reason = 'stale_index'
                    self._target = None
                    return []
                valid_entries.append((idx, key, label_text, odds_text))
            if not valid_entries:
                self._target = None
                return []
            all_rates = self.driver.query_all(_RATE)
            for idx, key, label_text, odds_text in valid_entries:
                if idx >= len(all_rates) or all_rates[idx] is None:
                    self._scan_rejected = True
                    self._last_scan_reject_reason = 'stale_index'
                    self._target = None
                    return []
                el = all_rates[idx]
                if _is_unsafe_control(el):
                    self._scan_rejected = True
                    self._last_scan_reject_reason = 'unsafe_control'
                    self._target = None
                    return []
                cur_label, cur_odds_text = _rate_parts(el)
                live_odds = parse_odds_decimal(cur_odds_text)
                expected_odds = parse_odds_decimal(odds_text)
                if not live_odds:
                    self._scan_rejected = True
                    self._last_scan_reject_reason = 'odds'
                    self._target = None
                    return []
                if (not cur_label or _norm_ci(cur_label) != _norm_ci(label_text)
                        or live_odds != expected_odds):
                    self._scan_rejected = True
                    self._last_scan_reject_reason = 'stale_index'
                    self._target = None
                    return []
                candidates.append(el)
                matched_targets.append((key, title, market, cur_label, selection, selection_id))
            self._target = matched_targets[0] if len(candidates) == 1 else None
            return candidates

        # Live Tipos mounts oddKey at fiber depth >= 1 and omits tooltips on some rate buttons.
        for el in self.driver.query_all(_RATE):
            if not el.is_visible():
                continue
            probe = _evaluate(el, '''(e, arg) => {
              ''' + _FIBER_WALK_JS + '''
              const key = walkFiber(e, mp => mp?.oddKey != null ? mp.oddKey : undefined);
              if (typeof key !== 'string' || !new RegExp('^(?:' + arg.pattern + ')$').test(key)) return null;
              const tips = e.querySelectorAll('[id^="tooltip_eventDetail_"]');
              if (tips.length > 1 || (tips.length === 1 && tips[0].id !== 'tooltip_eventDetail_' + key)) return {key, bad: 'tooltip'};
              const oddObj = walkFiber(e, mp => {
                for (const field of ['odd', 'odd1', 'oddX', 'odd2']) {
                  const o = mp?.[field];
                  if (o && typeof o === 'object' && o.key === key) return o;
                }
                return undefined;
              });
              if (oddObj && oddObj.isSuspended != null && oddObj.isSuspended !== false) return {key, bad: 'suspended'};
              let block = e.parentElement;
              while (block && !block.querySelector('.game-label-wrapper') && !block.matches('.event-detail-content')) {
                block = block.parentElement;
              }
              const norm = s => (typeof s === 'string' ? s : '').trim().replace(/\\u00a0/g, ' ').replace(/\\s+/g, ' ').toLowerCase();
              let hdrText = null;
              if (block && block.querySelector('.game-label-wrapper')) {
                const glws = block.querySelectorAll('.game-label-wrapper');
                if (glws.length !== 1) return {key, bad: 'market_ambiguous'};
                hdrText = glws[0].innerText;
              } else if (e.parentElement && e.parentElement.firstElementChild) {
                hdrText = e.parentElement.firstElementChild.innerText;
              }
              return {
                key,
                bad: null,
                selectable: e.classList.contains('selectable'),
                market_match: norm(hdrText) === norm(arg.market),
                odd_name: (oddObj && typeof oddObj.name === 'string') ? oddObj.name : null,
              };
            }''', {'pattern': key_pattern, 'market': market})
            if not isinstance(probe, dict):
                continue
            key = probe.get('key')
            if not isinstance(key, str) or not key_re.fullmatch(key):
                continue
            label_text, _odds_text = _rate_parts(el)
            odd_name = probe.get('odd_name')
            bad = probe.get('bad')
            reject_reason = None
            if bad is not None:
                reject_reason = str(bad)
            elif _is_unsafe_control(el):
                reject_reason = 'unsafe_control'
            elif probe.get('selectable') is not True:
                reject_reason = 'not_selectable'
            elif probe.get('market_match') is not True:
                reject_reason = 'market_match'
            elif not label_text or _norm_ci(label_text) not in allowed_labels:
                reject_reason = 'label_mismatch'
            elif odd_name is not None and _norm_ci(odd_name) != _norm_ci(label_text):
                reject_reason = 'odd_name'
            elif not self._read_candidate_odds(el):
                reject_reason = 'odds'
            if reject_reason is not None:
                self._scan_rejected = True
                self._last_scan_reject_reason = reject_reason
                self._target = None
                return []
            candidates.append(el)
            matched_targets.append((key, title, market, label_text, selection, selection_id))
        self._target = matched_targets[0] if len(candidates) == 1 else None
        return candidates

    def _find_selection_candidates(self, *, market, selection, market_id, selection_id, event_name):
        self._target = None
        self._last_tab_trace = []
        self._last_scan_reject_reason = None
        title = _text(self.driver, '.event-detail-title')
        if not self._on_event():
            self._last_tab_trace.append(self._trace_entry(tab_id=None, tab_idx=-1, step='skipped_pre', reason='not_on_event'))
            return None, []
        if self._cookie_visible():
            self._last_tab_trace.append(self._trace_entry(tab_id=None, tab_idx=-1, step='skipped_pre', reason='cookie_visible'))
            return None, []
        if not event_name or not market or not selection or not all(re.fullmatch('[0-9]+', x or '') for x in (market_id, selection_id)):
            self._last_tab_trace.append(self._trace_entry(tab_id=None, tab_idx=-1, step='skipped_pre', reason='invalid_args'))
            return None, []
        if _norm_dash(title) != _norm_dash(event_name):
            self._last_tab_trace.append(self._trace_entry(tab_id=None, tab_idx=-1, step='skipped_pre', reason='title_mismatch'))
            return None, []
        if not self._rates_loaded():
            self._last_tab_trace.append(self._trace_entry(tab_id=None, tab_idx=-1, step='skipped_pre', reason='rates_not_loaded'))
            return None, []
        if not self._is_betslip_clean_empty()[0]:
            self._last_tab_trace.append(self._trace_entry(tab_id=None, tab_idx=-1, step='skipped_pre', reason='betslip_not_empty'))
            return None, []
        allowed_labels = _build_allowed_labels(selection, event_name)
        candidates = self._scan_visible_rates(
            market=market,
            selection=selection,
            market_id=market_id,
            selection_id=selection_id,
            title=title,
            allowed_labels=allowed_labels,
        )
        if self._scan_rejected:
            self._last_tab_trace.append(self._trace_entry(tab_id='active', tab_idx=-1, step='rejected', reason=self._last_scan_reject_reason or 'rejected'))
            self._target = None
            return None, []
        if candidates:
            return _RATE, candidates
        if not self._ALLOW_TAB_SWITCH:
            self._target = None
            return _RATE, []

        market_norm = _norm_ci(market)
        ranked = []
        tabs_meta = self._read_group_tabs_meta()
        if tabs_meta is not _JS_UNSUPPORTED:
            if not tabs_meta:
                self._last_tab_trace.append(self._trace_entry(tab_id=None, tab_idx=-1, step='no_tabs', reason='no_group_tabs'))
                self._target = None
                return _RATE, []
            for entry in tabs_meta:
                if not isinstance(entry, dict):
                    continue
                idx = entry.get('idx')
                data_id = entry.get('data_id')
                is_sel = entry.get('selected') is True
                is_vis = entry.get('visible') is True
                if not is_vis or is_sel or not _tab_meta_is_safe(entry):
                    skip_r = 'selected' if is_sel else ('not_visible' if not is_vis else 'unsafe')
                    self._last_tab_trace.append(self._trace_entry(tab_id=data_id, tab_idx=idx, step='skipped_pre', reason=skip_r))
                    continue
                tab_text = _norm_ci(entry.get('text'))
                ranked.append((_tab_rank(market_norm, tab_text, idx), idx, data_id, tab_text))
        else:
            raw_tabs = self._query_group_tabs()
            if not raw_tabs:
                self._last_tab_trace.append(self._trace_entry(tab_id=None, tab_idx=-1, step='no_tabs', reason='no_group_tabs'))
                self._target = None
                return _RATE, []
            for idx, tab in enumerate(raw_tabs):
                if not tab.is_visible() or _tab_has_selected_class(tab) or not _tab_is_safe(tab):
                    skip_r = 'selected' if _tab_has_selected_class(tab) else ('not_visible' if not tab.is_visible() else 'unsafe')
                    self._last_tab_trace.append(self._trace_entry(tab_id=tab.get_attribute('data-id'), tab_idx=idx, step='skipped_pre', reason=skip_r))
                    continue
                tab_text = _norm_ci(tab.inner_text())
                ranked.append((_tab_rank(market_norm, tab_text, idx), idx, tab.get_attribute('data-id'), tab_text))
        ranked.sort(key=lambda item: item[0])

        switches = 0
        for _rank, dom_idx, tab_id, tab_text in ranked:
            if switches >= _MAX_GROUP_TABS:
                break
            if not self._on_event() or self._cookie_visible() or not self._is_betslip_clean_empty()[0]:
                self._last_tab_trace.append(self._trace_entry(tab_id=tab_id, tab_idx=dom_idx, step='skipped_pre', reason='guard_changed'))
                self._target = None
                return None, []
            tab = self._find_group_tab(tab_id, tab_text)
            if tab is None or not tab.is_visible() or _tab_has_selected_class(tab) or not _tab_is_safe(tab):
                self._last_tab_trace.append(self._trace_entry(tab_id=tab_id, tab_idx=dom_idx, step='skipped_pre', reason='refind_skip'))
                continue
            click_el = _tab_click_target(tab, tab_text)
            try:
                _evaluate(click_el, "e => { e.scrollIntoView({block:'center',inline:'nearest'}); return true; }")
                self._driver.wait_ms(25)
            except BrowserDriverError:
                pass
            dispose = getattr(click_el, 'dispose_hit_proof', None)
            try:
                xy, err = self._prepare_click_target(click_el)
            except BrowserDriverError as exc:
                if callable(dispose):
                    dispose()
                self._last_tab_trace.append(self._trace_entry(tab_id=tab_id, tab_idx=dom_idx, step='prepare_err', reason=type(exc).__name__))
                continue
            if err is not None or xy is None:
                last_hit = getattr(self, '_last_hit_error', None)
                hit_reason = getattr(last_hit, 'reason', None)
                hit_cy = getattr(last_hit, 'cy', None)
                if (hit_reason == 'occluded' and isinstance(hit_cy, (int, float))
                        and not isinstance(hit_cy, bool) and hit_cy < 220):
                    if callable(dispose):
                        dispose()
                    try:
                        _evaluate(click_el, "() => { window.scrollBy(0, -180); return true; }")
                        self._driver.wait_ms(25)
                        xy, err = self._prepare_click_target(click_el)
                    except BrowserDriverError as exc:
                        if callable(dispose):
                            dispose()
                        self._last_tab_trace.append(self._trace_entry(tab_id=tab_id, tab_idx=dom_idx, step='prepare_err', reason=type(exc).__name__, cy=hit_cy))
                        continue
                    last_hit = getattr(self, '_last_hit_error', None)
                    hit_reason = getattr(last_hit, 'reason', hit_reason)
                    hit_cy = getattr(last_hit, 'cy', hit_cy)
                if err is not None or xy is None:
                    if callable(dispose):
                        dispose()
                    self._last_tab_trace.append(self._trace_entry(tab_id=tab_id, tab_idx=dom_idx, step='prepare_err', reason=str(hit_reason or err or 'blocked'), cy=hit_cy))
                    continue
            switches += 1
            try:
                click_el.click()
            except BrowserDriverError as exc:
                if callable(dispose):
                    dispose()
                self._last_tab_trace.append(self._trace_entry(tab_id=tab_id, tab_idx=dom_idx, step='click_err', reason=type(exc).__name__))
                continue
            switched = False
            first_poll = (
                self._poll_tab_selected_and_rates(tab_id, tab_text)
                if isinstance(self.driver, ActiveCdpPageDriver)
                else _JS_UNSUPPORTED
            )
            if first_poll is not _JS_UNSUPPORTED:
                for attempt in range(75):
                    ready = first_poll if attempt == 0 else self._poll_tab_selected_and_rates(tab_id, tab_text)
                    if ready is True:
                        self._driver.wait_ms(30)
                        switched = True
                        break
                    self._driver.wait_ms(20)
            else:
                for _ in range(50):
                    if self._tab_is_selected(tab_id, tab_text) and self._rates_loaded():
                        self._driver.wait_ms(30)
                        switched = True
                        break
                    self._driver.wait_ms(30)
            if not switched:
                self._last_tab_trace.append(self._trace_entry(tab_id=tab_id, tab_idx=dom_idx, step='timeout', reason='not_selected'))
                continue
            if not self._on_event() or self._cookie_visible() or not self._is_betslip_clean_empty()[0]:
                self._last_tab_trace.append(self._trace_entry(tab_id=tab_id, tab_idx=dom_idx, step='skipped_pre', reason='post_click_guard'))
                self._target = None
                return None, []
            cur_title = _text(self.driver, '.event-detail-title')
            if _norm_dash(cur_title) != _norm_dash(event_name):
                self._last_tab_trace.append(self._trace_entry(tab_id=tab_id, tab_idx=dom_idx, step='skipped_pre', reason='title_changed'))
                self._target = None
                return None, []
            candidates = self._scan_visible_rates(
                market=market,
                selection=selection,
                market_id=market_id,
                selection_id=selection_id,
                title=cur_title,
                allowed_labels=allowed_labels,
            )
            if self._scan_rejected:
                self._last_tab_trace.append(self._trace_entry(tab_id=tab_id, tab_idx=dom_idx, step='rejected', reason=self._last_scan_reject_reason or 'rejected'))
                self._target = None
                return None, []
            if candidates:
                return _RATE, candidates
            self._last_tab_trace.append(self._trace_entry(tab_id=tab_id, tab_idx=dom_idx, step='scanned', reason='not_found'))

        self._target = None
        return _RATE, []

    def _read_candidate_odds(self, el):
        _label_text, odds_text = _rate_parts(el)
        return parse_odds_decimal(odds_text)

    def _read_betslip_payout_cents(self):
        if isinstance(self.driver, ActiveCdpPageDriver):
            # One fresh read per poll, including the Betsys summary fallback.
            snap = _eval_page_js(self.driver, '''sel => {
                ''' + _IS_VIS_JS + _UNIQUE_TEXT_JS + '''
                const roots = document.querySelectorAll('.ticket-main-wrapper');
                if (roots.length !== 1) return null;
                const root = roots[0];
                let payouts = root.querySelectorAll(sel);
                if (!payouts.length) payouts = document.querySelectorAll(sel);
                const direct = Array.from(payouts).filter(isVis);
                if (direct.length) return direct.length === 1 ? direct[0].innerText : null;
                return Array.from(root.querySelectorAll('.ticket-summary-item')).filter(isVis)
                    .map(el => [uniqueText(el,'.label-text'), uniqueText(el,'.fake-input .value')]);
            }''', ','.join(self._selectors.betslip_payout))
            if snap is not _JS_UNSUPPORTED:
                if isinstance(snap, str):
                    return parse_eur_cents(snap)
                if not isinstance(snap, list):
                    return None
                values = [v for k, v in snap if _norm_ci(k) in ('eventuálna výhra', 'možná výhra')]
                return parse_eur_cents(values[0]) if len(values) == 1 and values[0] else None
        payout = super()._read_betslip_payout_cents()
        if payout is not None:
            return payout
        root = self._betslip_root()
        if root is None:
            return None
        matches = []
        for item in root.query_all('.ticket-summary-item'):
            if not item.is_visible():
                continue
            label = _norm_ci(_text(item, '.label-text'))
            if label in ('eventuálna výhra', 'možná výhra'):
                val = _text(item, '.fake-input .value')
                parsed = parse_eur_cents(val) if val else None
                if parsed is not None:
                    matches.append(parsed)
        return matches[0] if len(matches) == 1 else None

    def _read_betslip_leg_info(self, leg_el):
        info = super()._read_betslip_leg_info(leg_el)
        w = self._wrapper()
        info['slip_key'] = w[2] if w and len(w) > 2 else None
        info['own_row'] = bool(self._target) and self._wrapper_selection_matches(
            info['slip_key'], self._target[0], self._event_id, self._target[5])
        if isinstance(leg_el, ActiveCdpElement):
            fields = _evaluate(leg_el, '''e => {
                ''' + _IS_VIS_JS + _UNIQUE_TEXT_JS + '''
                if (!e.isConnected) return null;
                return [e.getAttribute('data-selection-id'), uniqueText(e,'.event-name'),
                        uniqueText(e,'.game-name'), uniqueText(e,'.game-name > span:first-child'),
                        uniqueText(e,'.game-name > span:last-child'), uniqueText(e,'.tip-rate')];
            }''')
            if not fields:
                info.update(suspended=True, live_odds=None)
                return info
            sid, event, game_raw, mkt_txt, tip_txt, odds = fields
        else:
            sid = leg_el.get_attribute('data-selection-id')
            event = _text(leg_el, '.event-name')
            game_raw = _text(leg_el, '.game-name')
            mkt_txt = _text(leg_el, '.game-name > span:first-child')
            tip_txt = _text(leg_el, '.game-name > span:last-child')
            odds = _text(leg_el, '.tip-rate')
        game_lines = [ln.strip() for ln in (game_raw or '').splitlines() if ln.strip()]
        if len(game_lines) == 2:
            mkt_txt, tip_txt = game_lines
        if (not self._on_event() or not self._target or not w or w[0] is not True or w[1] is not False
                or not self._wrapper_selection_matches(w[2], self._target[0], self._event_id, self._target[5])
                or sid not in (None, self._target[5])
                or _norm_dash(event) != _norm_dash(self._target[1])
                or _norm_ci(mkt_txt) != _norm_ci(self._target[2])
                or _norm_ci(tip_txt) != _norm_ci('Tip: ' + self._target[3])):
            info['suspended'] = True
        elif not info['suspended']:
            info['selection_id'] = self._target[5]
        info['live_odds'] = parse_odds_decimal(odds)
        return info

    def _is_requested_leg(self, info, **request):
        # The ticket state names the exact event, market and tip, suspended or not.
        return info.get('own_row') is True

    def _verify_betslip_leg_matches(self, leg_info, *, selection, selection_id):
        return bool(self._target and not leg_info['suspended'] and self._target[4:] == (selection, selection_id))

TIPOS_BALANCE_SELECTORS = (
    'header.header .top-row__desktop-buttons [class*="balance" i]',
    'header.header .top-row__desktop-buttons [class*="money" i]',
    'header.header .top-row__desktop-buttons [class*="credit" i]',
    'header.header .top-row__desktop-buttons [class*="kredit" i]',
    'header.header [data-test-role="user-balance"]',
    'header.header .user-information__balance',
    '[data-test-role="user-balance"]',
)
_STRICT_EUR_AMOUNT_RE = re.compile(
    r"(?<![\d.,\-\u2212])(\d{1,3}(?:[\s\u00a0]\d{3})+|\d{1,3}(?:\.\d{3})+|\d{1,3}(?:,\d{3})+|\d+)(?:([.,])(\d{1,2}))?(?![\d]|[.,]\d)\s*(?:€|EUR\b)",
    re.IGNORECASE,
)
_STRICT_EUR_PREFIX_RE = re.compile(
    r"(?<![\-\u2212])(?:€|\bEUR)\s*(\d{1,3}(?:[\s\u00a0]\d{3})+|\d{1,3}(?:\.\d{3})+|\d{1,3}(?:,\d{3})+|\d+)(?:([.,])(\d{1,2}))?(?![\d]|[.,]\d)(?!\s*b\.)",
    re.IGNORECASE,
)


def _extract_strict_eur_cents(text):
    if not isinstance(text, str) or not text:
        return None
    cleaned = " ".join(text.split())
    for pat in (_STRICT_EUR_AMOUNT_RE, _STRICT_EUR_PREFIX_RE):
        for m in pat.finditer(cleaned):
            if re.search(r"(?:^|:)\s*[\-\u2212]\s*$", cleaned[:m.start()]):
                continue
            raw_whole = m.group(1)
            dec_sep = m.group(2)
            frac = m.group(3) or "00"
            if dec_sep and dec_sep in raw_whole:
                continue
            whole = re.sub(r"[\s\u00a0.,]", "", raw_whole)
            if len(frac) == 1:
                frac = frac + "0"
            cents = parse_eur_cents(f"{whole}.{frac} EUR")
            if cents is not None and cents >= 0:
                return cents
    return None


class TiposDryRunAdapter(_TiposPreparation):
    """Cold CDP slot. No cookie interaction, authentication, submission or cancellation."""

    _event_pattern = re.compile(r'https://tipkurz\.etipos\.sk/zapas/([0-9]+)(?:c[a-zA-Z0-9]+)?')
    _payout_may_blur = True

    def __init__(self, driver, **kwargs):
        if not isinstance(driver, ActiveCdpPageDriver):
            raise TypeError('Expected managed CDP slot')
        super().__init__(driver, selectors=TIPOS_ACTIVE_SELECTORS, **kwargs)
        self._event_id = self._target = None

    def _rates_loaded(self):
        found = _eval_page_js(self.driver, 'sel => !!document.querySelector(sel)', _RATE)
        return bool(self.driver.query_all(_RATE)) if found is _JS_UNSUPPORTED else found is True

    def _read_logged_in_and_balance(self):
        w = self._wrapper()
        if self._event_id is not None:
            if not self._on_event() or not w or w[0] is not True:
                return False, None, None, None
        else:
            url = self.driver.url
            if (
                not isinstance(url, str)
                or not url.startswith('https://tipkurz.etipos.sk/')
                or 'logout-rg' in url.lower()
                or '/error/' in url.lower()
                or not w
                or w[0] is not True
            ):
                return False, None, None, None
        balance_minor = None
        for sel in TIPOS_BALANCE_SELECTORS:
            try:
                els = self.driver.query_all(sel)
            except Exception:
                continue
            for el in els[:4]:
                try:
                    if not el.is_visible():
                        continue
                    parsed = _extract_strict_eur_cents(el.inner_text())
                except Exception:
                    continue
                if parsed is not None:
                    balance_minor = parsed
                    break
            if balance_minor is not None:
                break
        return True, balance_minor, None, '.ticket-main-wrapper'

    def prepare_leg(self, match_url, *args, fixture, **kwargs):
        match = self._event_pattern.fullmatch(match_url)
        if not match or match[1] != fixture or self._event_id is not None:
            raise LiveExecutionForbiddenError('Unbound or repeated Tipos preparation')
        self._event_id = fixture
        return super().prepare_leg(match_url, *args, **kwargs)

    def _pick_matches_request(self, el, **kwargs):
        if (not self._target or not super()._pick_matches_request(el, **kwargs)
                or not self._on_event() or self._cookie_visible()
                or not self.check_session_health(record_audit=False).healthy
                or not self._is_betslip_clean_empty()[0]):
            return False
        key, title, market, label, _, _ = self._target
        probe = _evaluate(el, '(e,arg) => (' + _SCAN_VISIBLE_RATES_JS + ')(arg,e)',
                          {'rate_sel': _RATE, 'pattern': re.escape(key)})
        if (not isinstance(probe, dict) or _norm_dash(probe.get('title')) != _norm_dash(title)
                or len(probe.get('matches', [])) != 1):
            return False
        rate = probe['matches'][0]
        return (rate['key'] == key and rate['bad'] is None and rate['selectable'] is True
                and _norm_ci(rate['hdr_text']) == _norm_ci(market)
                and _norm_ci(rate['label_text']) == _norm_ci(label)
                and (rate['odd_name'] is None or _norm_ci(rate['odd_name']) == _norm_ci(label)))

    def _read_betslip_payout_cents(self):
        # Live Tipos Betsys commits/formats stake & recalculates Eventuálna výhra on input blur.
        blurred = False
        before_payout = None
        stake_sel, stake_el, stake_err = self._locate_stake_input()
        if stake_el is not None and stake_err is None and self._stake_field_matches(stake_el, stake_sel):
            if _evaluate(stake_el, 'e => document.activeElement === e') is True:
                before_payout = super()._read_betslip_payout_cents()
                _evaluate(stake_el, 'e => { e.blur(); return true; }')
                blurred = True
        payout = super()._read_betslip_payout_cents()
        if not blurred:
            return payout
        if payout is not None and (before_payout is None or payout != before_payout):
            return payout
        waited_ms = 0
        while waited_ms < 400:
            step_ms = min(30, 400 - waited_ms)
            self._driver.wait_ms(step_ms)
            waited_ms += step_ms
            payout = super()._read_betslip_payout_cents()
            if payout is not None and (before_payout is None or payout != before_payout):
                return payout
            if before_payout is not None and payout == before_payout and waited_ms >= 240:
                return payout
        return payout

    def _visible_guest_selector(self):
        for sel in self._selectors.logged_out_indicators:
            try:
                els = self.driver.query_all(sel)
            except BrowserDriverError:
                raise
            except Exception:
                continue
            for el in els:
                try:
                    if el.is_visible():
                        return sel
                except BrowserDriverError:
                    raise
                except Exception:
                    continue
        return None

    def check_session_health(self, **kwargs):
        record_audit = bool(kwargs.get('record_audit', True))
        eff_audit = self._resolve_audit(kwargs.get('audit')) if record_audit else None
        health = super().check_session_health(**{**kwargs, 'record_audit': False})
        result = health

        # Keep hard access gates (401/403/407/429/CAPTCHA/WAF/unexpected origin) and 2FA strictly fail-closed.
        if not (
            health.status == SessionHealthStatus.NEEDS_ATTENTION
            and health.anomaly_code != AnomalyCode.DOM_SELECTOR_MISSING
        ):
            raw_url = self.driver.url
            if not isinstance(raw_url, str) or not raw_url.startswith('https://tipkurz.etipos.sk/'):
                result = SessionHealthResult(
                    self.bookmaker,
                    SessionHealthStatus.NEEDS_ATTENTION,
                    logged_in=False,
                    healthy=False,
                    needs_attention=True,
                    attention_reason='unexpected_origin',
                    anomaly_code=AnomalyCode.ACCESS_DENIED_WAF,
                    detail='unexpected_origin',
                    checked_at=self._now(kwargs.get('observed_at')),
                    gate=health.gate,
                    page_url=health.page_url,
                    metadata={'selector': None, 'selector_status': self._selectors.selector_status},
                )
            else:
                url_logout_rg = 'logout-rg' in raw_url.lower()
                wrapper = self._wrapper()
                wrapper_logged_out = (
                    isinstance(wrapper, (list, tuple)) and len(wrapper) >= 1 and wrapper[0] is False
                )
                wrapper_logged_in = (
                    isinstance(wrapper, (list, tuple)) and len(wrapper) >= 1 and wrapper[0] is True
                )
                guest_sel = self._visible_guest_selector()
                if wrapper_logged_in and guest_sel is not None:
                    result = SessionHealthResult(
                        self.bookmaker,
                        SessionHealthStatus.NEEDS_ATTENTION,
                        logged_in=False,
                        healthy=False,
                        needs_attention=True,
                        attention_reason='conflicting_session',
                        anomaly_code=AnomalyCode.UNCERTAIN,
                        detail='conflicting_session',
                        checked_at=self._now(kwargs.get('observed_at')),
                        gate=health.gate,
                        page_url=health.page_url,
                        metadata={'selector': guest_sel, 'selector_status': self._selectors.selector_status},
                    )
                elif url_logout_rg or wrapper_logged_out or (guest_sel is not None and not wrapper_logged_in):
                    result = SessionHealthResult(
                        self.bookmaker,
                        SessionHealthStatus.LOGGED_OUT,
                        logged_in=False,
                        healthy=False,
                        needs_attention=False,
                        attention_reason=None,
                        anomaly_code=AnomalyCode.LOGGED_OUT,
                        # Responsible-gaming logout is not an ordinary expiry. Keep the cause visible.
                        detail='tipos_logout_rg' if url_logout_rg else 'tipos_guest_detected',
                        checked_at=self._now(kwargs.get('observed_at')),
                        gate=health.gate,
                        page_url=health.page_url,
                        metadata={
                            'selector': guest_sel or '.ticket-main-wrapper',
                            'selector_status': self._selectors.selector_status,
                        },
                    )

        if record_audit and eff_audit is not None:
            state = kwargs.get('state', 'SESSION_CHECK')
            skip_shot = (
                self._minimal_prep_screenshots
                and state == 'PREPARE'
                and result.healthy
                and result.anomaly_code == AnomalyCode.NONE
            )
            shot = None if skip_shot else self._safe_screenshot()
            dom_html = self._capture_dom_html(
                (*self._selectors.logged_in_indicators, *self._selectors.logged_out_indicators, 'header')
            )
            seq = self._record_audit(
                audit=eff_audit,
                leg=kwargs.get('leg'),
                state=state,
                action='check_login',
                selector=result.metadata.get('selector'),
                element_text=None,
                outcome='ok' if result.healthy else result.status.value,
                error_code=None if result.anomaly_code == AnomalyCode.NONE else result.anomaly_code.value,
                error=None if result.healthy else result.detail,
                after_screenshot=shot,
                dom_snapshot=dom_html,
                meta={
                    'logged_in': result.logged_in,
                    'status': result.status.value,
                    'anomaly_code': result.anomaly_code.value,
                    'gate_kind': result.gate.value,
                    'balance_present': result.balance_minor is not None,
                },
            )
            result = replace(result, audit_step_seq=seq)
        return result

    def submit_leg(self, prepared_leg=None, *, dry_run=True, **kwargs):
        if (dry_run is not False or getattr(self, '_submit_trace', None) is None
                or self._last_owned_prepared is not prepared_leg):
            raise LiveExecutionForbiddenError('Supervised broker required')
        return super().submit_leg(prepared_leg, dry_run=False, **kwargs)

    def cancel_leg_online(self, *args, **kwargs):
        raise LiveExecutionForbiddenError('Tipos preparation only')


class TiposAdapter(_TiposPreparation):
    # Offline mock-only Playwright adapter: mock_bookmakers.py uses active-tab and tests_tipos asserts zero clicks on unknown IDs.
    _ALLOW_TAB_SWITCH = False

    def __init__(self, page_or_driver, **kwargs):
        super().__init__(page_or_driver, bookmaker=self.BOOKMAKER, selectors=TIPOS_ACTIVE_SELECTORS, **kwargs)
        if not isinstance(self.driver, PlaywrightPageDriver):
            raise LiveExecutionForbiddenError('Tipos requires offline Playwright')
        self._page = self.driver.raw_page
        self._offline()
        self._blocked = False
        self._page.on('response', self._response)
        self._target = self._event_id = self._prepared_key = None
        self._accepted = self._refund = self._proof = None
        self._opening = False

    def _response(self, response):
        if response.status >= 300:
            self._blocked = True

    def _offline(self, dry_run=True):
        assert_offline_only()
        if dry_run is not True or self._page.evaluate('navigator.onLine') is not False:
            raise LiveExecutionForbiddenError('Tipos is offline dry-run only')

    def _read_logged_in_and_balance(self):
        self._offline()
        balance = _text(self.driver, _BALANCE)
        if (self._blocked or not self.driver.url.startswith('https://tipkurz.etipos.sk/') or not balance
                or not re.fullmatch(r'(?:Účet · )?[0-9]+(?:[.,][0-9]{2})?\s*€', balance)):
            return False, None, None, None
        return super()._read_logged_in_and_balance()

    def _prepare_click_target(self, el):
        self._offline()
        if self._blocked or not self.check_session_health(record_audit=False).healthy:
            return None, 'tipos_session_blocked'
        if self._event_id and not self._on_event():
            return None, 'tipos_event_changed'
        if hasattr(el, 'assert_hit_target') and not callable(el.assert_hit_target):
            return None, 'tipos_hit_unverifiable'
        xy, error = super()._prepare_click_target(el)
        if error or callable(getattr(el, 'assert_hit_target', None)):
            return xy, error
        # R24 predates the shared hit guard. Never accept blind coordinates.
        if not _evaluate(el, '''e => { const r=e.getBoundingClientRect();
            return e.isConnected && !e.closest('[inert]') && getComputedStyle(e).pointerEvents!=='none'
              && e.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2)); }'''):
            return None, 'tipos_hit_target_blocked'
        return xy, None

    def _decline(self):
        from playwright.sync_api import Error
        buttons = [e for e in self.driver.query_all(_COOKIE) if e.is_visible()]
        if len(buttons) != 1:
            return None
        button = buttons[0]
        pin = None
        try:
            pin = button._locator.element_handle(timeout=500)
            if not pin or self._prepare_click_target(button)[1]:
                return None
            pin.hover(timeout=500)
            if (button.inner_text().strip() != 'Odmietnuť' or _is_unsafe_control(button)
                    or button.get_attribute('aria-label') not in (None, '', 'Odmietnuť')):
                return None
            xy, error = self._prepare_click_target(button)
            if error or not xy or not _evaluate(button, '(b,p)=>b===p && !b.form && !b.closest("form")', pin):
                return None
            pin.click(timeout=500)
            return xy
        except (Error, BrowserDriverError):
            return None
        finally:
            if pin is not None:
                pin.dispose()

    def check_session_health(self, **kwargs):
        health = super().check_session_health(**kwargs)
        if not self._opening or kwargs.get('response_meta') is None or not health.healthy:
            return health
        self._opening = False
        banners = self._cookie_visible()
        if not banners or not self._on_event():
            return health
        before = self._safe_screenshot() if kwargs.get('audit') is not None else None
        xy = self._decline() if len(banners) == 1 else None
        seq = self._record_audit(audit=kwargs.get('audit'), leg=kwargs.get('leg'), state='COOKIE_OVERLAY',
                                 action='open_match', selector=_COOKIE, click_xy=xy, mark_click=bool(xy),
                                 before_screenshot=before, after_screenshot=self._safe_screenshot() if before else None,
                                 outcome='cookie_refused' if xy else 'cookie_blocked')
        current = super().check_session_health(**{**kwargs, 'response_meta': None, 'observed_at': None})
        if not current.healthy or (xy and not self._cookie_visible()):
            return current
        return replace(current, healthy=False, status=SessionHealthStatus.NEEDS_ATTENTION, needs_attention=True,
                       anomaly_code=AnomalyCode.DOM_SELECTOR_MISSING, detail='cookie_blocked',
                       attention_reason='cookie_blocked', audit_step_seq=seq)

    def prepare_leg(self, match_url, *args, **kwargs):
        self._offline()
        self._target = self._prepared_key = self._event_id = None
        event = _EVENT.fullmatch(match_url) if isinstance(match_url, str) else None
        if not event or self._blocked:
            raise LiveExecutionForbiddenError('blocked or unsupported Tipos event')
        self._event_id = event[1]
        self._opening = True
        try:
            result = super().prepare_leg(match_url, *args, **kwargs)
        finally:
            self._opening = False
        if result.ready:
            self._prepared_key = self._key(result)
            return self._check_identity(result)
        return result

    def recheck_prepared_leg(self, prepared, **kwargs):
        self._offline()
        checked = self._check_identity(prepared)
        if not checked.ready:
            return checked
        return self._check_identity(super().recheck_prepared_leg(checked, **kwargs))

    def _rates_loaded(self):
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        try:
            self._page.locator(_RATE).first.wait_for(state='attached', timeout=self._action_timeout_s * 1000)
        except PlaywrightTimeout:
            return False
        return True

    def submit_leg(self, prepared_leg, *, dry_run=True, **kwargs):
        self._offline(dry_run)
        return super().submit_leg(self._check_identity(prepared_leg), dry_run=True, **kwargs)

    def _navigate_to_tickets_view(self, tickets_url):
        return None, 'unverified_tickets_url' if tickets_url else None

    def _navigate_to_ledger_view(self, ledger_url):
        return False  # No verified ledger URL; require both observations in the fixture.

    def _find_exact_ticket_rows(self, ticket_id):
        rows = [r for r in self.driver.query_all(_DETAIL) if r.get_attribute('data-ticket-id') == ticket_id]
        if len(rows) != 1:
            return _DETAIL, []
        row = rows[0]
        status = row.get_attribute('data-status')
        labels = {'accepted': 'Prijatý', 'cancelled': 'Stornovaný', 'rejected': 'Zamietnutý', 'settled': 'Vyhodnotený'}
        cents = _eur(_text(row, '[data-field="stake"]'))
        if (not row.is_visible() or _text(row, '[data-field="ticket-id"]') != ticket_id
                or status not in labels or _text(row, '[data-field="status"]') != labels[status]
                or row.get_attribute('data-ticket-status') not in (None, status)
                or not cents or row.get_attribute('data-stake-cents') != str(cents)):
            return _DETAIL, []
        return _DETAIL, rows

    def _find_scoped_storno_button(self, ticket_row):
        clock = _text(ticket_row, self.selectors.storno_countdown[0]) or ''
        sel, buttons = super()._find_scoped_storno_button(ticket_row)
        if (ticket_row.get_attribute('data-status') != 'accepted'
                or ticket_row.get_attribute('data-stake-cents') != str(self._refund)
                or not re.fullmatch('00:(?:0[1-9]|[1-5][0-9])|01:00', clock)
                or len(buttons) != 1 or buttons[0].inner_text().strip() != 'Stornovať e-tiket'):
            return sel, []
        return sel, buttons

    def _bind_ticket(self, request, accepted_at, kwargs):
        self._accepted = self._refund = self._proof = None
        self._target = self._prepared_key = self._event_id = None
        ticket_id = request if isinstance(request, str) else request.ticket_id
        if not isinstance(ticket_id, str) or not ticket_id or _clean_ticket_id(ticket_id) != ticket_id:
            raise ValueError('exact ticket ID required')
        if accepted_at is None:
            accepted_at = kwargs.get('placed_at')
        if isinstance(request, CancelTicketRequest):
            if accepted_at is None:
                accepted_at = request.accepted_at
            kwargs.setdefault('expected_refund_cents', request.expected_refund_cents)
        elif isinstance(request, TicketStatusRequest):
            if accepted_at is None:
                accepted_at = request.metadata.get('accepted_at')
            kwargs.setdefault('expected_stake_cents', request.expected_stake_cents)
        self._accepted = accepted_at if _positive_time(accepted_at) else None
        self._refund = _resolve_expected_refund_cents(expected_refund_cents=kwargs.get('expected_refund_cents'),
            expected_stake_cents=kwargs.get('expected_stake_cents'), expected_stake_eur=kwargs.get('expected_stake_eur'))
        return ticket_id

    def cancel_leg_online(self, ticket_id, *, accepted_at=None, event_start_at=None, is_live=False,
                          is_virtual=False, is_mixed=False, now_ts=None, dry_run=True, **kwargs):
        self._offline(dry_run)
        tid = self._bind_ticket(ticket_id, accepted_at, kwargs)
        flags = (is_live, is_virtual, is_mixed)
        if isinstance(ticket_id, CancelTicketRequest):
            if now_ts is None:
                now_ts = ticket_id.requested_at
            flags += tuple(ticket_id.metadata.get(k, False) for k in ('is_live', 'is_virtual', 'is_mixed'))
            if event_start_at is None:
                event_start_at = ticket_id.event_start_at
            if _positive_time(event_start_at):
                for limit in (ticket_id.event_start_at, ticket_id.ticket_storno_deadline_at):
                    if limit is not None:
                        event_start_at = min(event_start_at, limit)
        now = self._now(now_ts)
        valid = (all(flag is False for flag in flags) and self._accepted is not None and _positive_time(event_start_at)
                 and _positive_time(now_ts if now_ts is not None else now) and now >= self._accepted)
        window = evaluate_storno_window(self.bookmaker, self._accepted, now, event_start_at=event_start_at) if valid else None
        if not window or not window.eligible or not window.remaining_sec:
            anomaly = AnomalyCode.STORNO_WINDOW_EXPIRED if window else AnomalyCode.STORNO_FAILED
            reason = 'storno_window_expired' if window else 'unsafe_storno_window_or_type'
            seq = self._record_audit(audit=kwargs.get('audit'), leg=kwargs.get('leg'), state='STORNO', action='error',
                                     ticket_id=tid, outcome=reason, error_code=anomaly.value, error=reason)
            return StornoResult(StornoStatus.STORNO_FAILED, self.bookmaker, tid, True, False, now,
                                reason=reason, anomaly_code=anomaly, audit_step_seq=seq)
        return super().cancel_leg_online(ticket_id, accepted_at=self._accepted, event_start_at=event_start_at,
                                         now_ts=now, dry_run=True, **kwargs)

    def query_ticket_status(self, ticket_id, *, accepted_at=None, **kwargs):
        self._offline()
        self._bind_ticket(ticket_id, accepted_at, kwargs)
        return super().query_ticket_status(ticket_id, accepted_at=self._accepted, **kwargs)

    def _extract_ticket_id_cancelled_proof(self, ticket_id, *, observed_at):
        _, rows = self._find_exact_ticket_rows(ticket_id)
        if not rows or rows[0].get_attribute('data-status') != 'cancelled':
            return None
        row = rows[0]
        ref = (row.get_attribute('data-cancellation-ref') or '').strip()
        at = _timestamp(row.get_attribute('data-cancelled-at'))
        evidence = row.get_attribute('data-evidence-type')
        if (evidence not in (None, 'provider_ticket_cancelled') or not ref or not self._accepted
                or not self._accepted <= at <= observed_at
                or row.get_attribute('data-stake-cents') != str(self._refund)):
            return None
        self._proof = TicketIdCancelledProof(ticket_id, self.bookmaker, ref, at,
                                             evidence_type=evidence or 'provider_ticket_cancelled')
        return self._proof

    def _extract_ledger_credit_proof(self, ticket_id, *, observed_at):
        rows = [r for r in self.driver.query_all(self.selectors.ledger_credit_row[0])
                if r.get_attribute('data-ticket-id') == ticket_id]
        if not self._proof or len(rows) != 1:
            return None
        row = rows[0]
        entry = (row.get_attribute('data-ledger-entry-id') or '').strip()
        at = _timestamp(row.get_attribute('data-confirmed-at'))
        source = row.get_attribute('data-ledger-source')
        amount = row.get_attribute('data-amount')
        if (not row.is_visible() or not entry or entry == self._proof.cancellation_ref
                or not _evaluate(row, 'r=>!r.closest("[data-test-role=ticket-receipt]")')
                or source not in (None, 'ledger_credit') or row.get_attribute('data-evidence-type') not in (None, 'ledger_credit')
                or _is_ledger_debit_row(row, row.inner_text(), amount)
                or (amount is not None and _eur(amount) != self._refund)
                or not self._proof.cancelled_at <= at <= observed_at or row.get_attribute('data-direction') != 'credit'
                or row.get_attribute('data-currency') != 'EUR' or row.get_attribute('data-refunded-cents') != str(self._refund)
                or row.inner_text().strip() != 'Storno e-tiketu'):
            return None
        return LedgerCreditProof(ticket_id, self.bookmaker, entry, self._refund, at, source=source or 'ledger_credit')
