"""Synottip offline only. R18 betslip; authenticated and offer controls provisional."""
import re
from decimal import Decimal

from ..journal import LiveExecutionForbiddenError
from ..readers.models import TicketReadStatus, parse_eur_cents
from ..readers.selectors import SYNOTTIP_SELECTORS as R
from .base import (ActiveSelectorMap, AnomalyCode, BaseBrowserExecutionAdapter, PilotLockError,
                   StornoResult, StornoStatus, _contains_exact_ticket_id, _is_unsafe_control, _norm_ci)
from .driver import ActiveCdpPageDriver
from .tipos import (_FIBER_WALK_JS, _IS_VIS_JS, _JS_UNSUPPORTED, _RATE, _TiposPreparation,
                    _UNIQUE_TEXT_JS, _eval_page_js, _evaluate, _text)

_MATCH = re.compile(r'https://sport\.synottip\.sk/zapas/([0-9]+)cxx[0-9]+')
SYNOTTIP_ACTIVE_SELECTORS = ActiveSelectorMap(
    bookmaker=R.bookmaker, dom_source='R18 betslip; provisional offline controls',
    logged_in_indicators=('header[data-logged-in="true"]',),
    balance_display=('header[data-logged-in="true"] .balance',), guest_text_markers=('Prihlásiť sa',),
    betslip_wrapper=R.betslip_wrapper, betslip_leg=R.betslip_leg, betslip_match=R.betslip_match,
    betslip_selection=R.betslip_selection, betslip_odds=R.betslip_odds, betslip_suspended=R.betslip_suspended,
    betslip_empty_markers=('[data-test-role="tips__empty"]', '.ticket-empty'),
    betslip_empty_texts=R.betslip_empty_texts, require_empty_marker_before_pick=True,
    betslip_count=R.betslip_count, betslip_remove_marker=R.betslip_remove_marker,
    betslip_stake_input=R.betslip_stake_input, betslip_payout=R.betslip_payout,
    stake_cap_banner=R.stake_cap_banner, submit_button=('button[data-test-role="summary__submit"]',),
    ticket_receipt=R.ticket_receipt, open_ticket_row=R.open_ticket_row, unsafe_action_selectors=R.unsafe_action_selectors,
)


class SynottipAdapter(BaseBrowserExecutionAdapter):
    BOOKMAKER = R.bookmaker
    _pick = None

    def _default_selector_map(self):
        return SYNOTTIP_ACTIVE_SELECTORS

    def prepare_leg(self, match_url, market, selection, stake_eur, min_acceptable_odds, **kwargs):
        match = _MATCH.fullmatch(match_url) if isinstance(match_url, str) else None
        self._url = match_url if match else ''
        self._fixture = match[1] if match else None
        self._pick = None
        self._price = str(kwargs.get('expected_odds') or min_acceptable_odds)
        kwargs.setdefault('allow_balance_below_stake', False)
        return super().prepare_leg(self._url, market, selection, stake_eur, min_acceptable_odds, **kwargs)

    def _clear_view(self):
        return self._driver.url == self._url and not any(e.is_visible() for e in self._driver.query_all(
            'dialog,[role="dialog"],[aria-modal="true"],.modal,.popup,.cookie-banner'))

    def _find_selection_candidates(self, *, market, selection, selection_id=None, market_id=None, event_name=None):
        if (not self._clear_view() or not all((event_name, market, selection, self._fixture))
                or not all(isinstance(i, str) and re.fullmatch('[0-9]+', i) for i in (selection_id, market_id))):
            return None, []
        css = (f'button[type="button"]:not(form button)[data-event-id="{self._fixture}"]'
               f'[data-market-id="{market_id}"][data-selection-id="{selection_id}"]')
        els = self._driver.query_all(css)
        if len(els) != 1:
            return css, []
        el = els[0]
        if (not el.is_visible() or not el.is_enabled() or _is_unsafe_control(el)
                or [el.get_attribute('data-' + k) for k in ('event', 'market', 'selection')] != [event_name, market, selection]
                or self._read_candidate_odds(el) is None):
            return css, []
        self._pick = (market_id, selection_id, event_name, f'{market}: {selection}')
        return css, els

    def _read_candidate_odds(self, el):
        value = el.inner_text().strip().replace(',', '.')
        if self._clear_view() and re.fullmatch(r'[0-9]+\.\d{2}', value) and Decimal(value) == Decimal(self._price):
            return Decimal(value)
        return None

    def _read_betslip_leg_info(self, leg_el):
        info = super()._read_betslip_leg_info(leg_el)
        if (not self._pick or not self._clear_view() or leg_el.get_attribute('data-event-id') != self._fixture
                or (leg_el.get_attribute('data-market-id'), info['selection_id'], info['match_text'],
                    info['selection_text']) != self._pick or info['live_odds'] != Decimal(self._price)):
            info.update(suspended=True, live_odds=None)
        return info

    def _inspect_receipt_modal(self):
        visible = [e for e in self._driver.query_all(','.join(R.ticket_receipt)) if e.is_visible()]
        if len(visible) > 1:
            return self._ambiguous_receipt()
        if not visible:
            return None
        tid = visible[0].get_attribute('data-ticket-id')
        receipt = super()._inspect_receipt_modal()
        if receipt and receipt['raw_status'] == 'multiple_receipts':
            return receipt
        if (receipt and tid and receipt['ticket_id'] == tid and _contains_exact_ticket_id(receipt['text'], tid)
                and receipt['status'] in (TicketReadStatus.ACCEPTED, TicketReadStatus.OPEN)
                and receipt['accepted_odds'] and (receipt['accepted_stake_cents'] or 0) > 0):
            return receipt
        return None

    def submit_leg(self, prepared_leg, *, dry_run=True, **kwargs):
        if dry_run is not True:
            raise PilotLockError('Synottip offline only')
        return super().submit_leg(prepared_leg, dry_run=True, **kwargs)

    def cancel_leg_online(self, ticket_id, *, dry_run=True, audit=None, leg=None, now_ts=None, **kwargs):
        # HP §11.9: telephone only, never inspect or press a cancellation control.
        if type(dry_run) is not bool or getattr(ticket_id, 'bookmaker', self.BOOKMAKER) != self.BOOKMAKER:
            raise ValueError('Invalid cancellation request')
        tid = getattr(ticket_id, 'ticket_id', ticket_id)
        if not isinstance(tid, str) or not re.fullmatch('[A-Za-z0-9_-]{1,128}', tid):
            raise ValueError('Invalid ticket ID')
        seq = self._record_audit(audit=self._resolve_audit(audit), leg=leg, state='STORNO', action='error',
                                 ticket_id=tid, outcome='no_online_storno', error_code=AnomalyCode.STORNO_FAILED.value)
        return StornoResult(StornoStatus.STORNO_FAILED, self.BOOKMAKER, tid, dry_run, False, self._now(now_ts),
                            reason='no_online_storno', anomaly_code=AnomalyCode.STORNO_FAILED, audit_step_seq=seq)


SYNOTTIP_DRY_RUN_SELECTORS = ActiveSelectorMap(
    bookmaker=R.bookmaker,
    dom_source='Live R27 Betsys match page + MobX ticketWrapper probe',
    logged_out_indicators=('[data-test-role="login"]', '[data-test-role="guest"]'),
    guest_text_markers=('Prihlásiť', 'Prihlásiť sa', 'Platnosť prihlásenia vypršala'),
    selection_candidates=(_RATE,),
    betslip_wrapper=R.betslip_wrapper,
    betslip_leg=R.betslip_leg,
    betslip_selection=R.betslip_selection,
    betslip_match=R.betslip_match,
    betslip_odds=R.betslip_odds,
    betslip_suspended=R.betslip_suspended,
    betslip_empty_markers=R.betslip_empty_markers,
    betslip_empty_texts=R.betslip_empty_texts,
    require_empty_marker_before_pick=True,
    betslip_remove_marker=('[data-test-role="tips__remove"]', 'i.remove-link'),
    betslip_count=R.betslip_count,
    betslip_stake_input=R.betslip_stake_input,
    betslip_payout=R.betslip_payout,
    stake_cap_banner=R.stake_cap_banner,
    submit_button=(
        'button[type="button"][data-test-role="summary__submit"]',
        'button[data-test-role="summary__submit"]',
        'button[data-test-role="ticket-submit"]',
    ),
    ticket_receipt=R.ticket_receipt,
    open_ticket_row=R.open_ticket_row,
    storno_countdown=(','.join(R.storno_countdown),),
    storno_button=('button[type="button"][data-test-role="ticket__storno"]',),
    ledger_credit_row=('[data-test-role="ledger__credit-row"]',),
    unsafe_action_selectors=(*R.unsafe_action_selectors, '[data-test-role="logout"]'),
)


class SynottipDryRunAdapter(_TiposPreparation):
    """Cold CDP slot for Synottip Betsys. Handles MobX ObservableArray tickets. Never submit or cancel."""

    BOOKMAKER = R.bookmaker
    _payout_may_blur = True
    _event_pattern = re.compile(r'https://sport\.synottip\.sk/zapas/([0-9]+)(?:c[a-zA-Z0-9]+)?')

    def __init__(self, driver, **kwargs):
        if not isinstance(driver, ActiveCdpPageDriver):
            raise TypeError('Expected managed CDP slot')
        super().__init__(driver, bookmaker=self.BOOKMAKER, selectors=SYNOTTIP_DRY_RUN_SELECTORS, **kwargs)
        self._event_id = self._target = None

    def _rates_loaded(self):
        loaded = _eval_page_js(self.driver, 'sel => document.querySelector(sel) !== null', _RATE)
        return bool(self.driver.query_all(_RATE)) if loaded is _JS_UNSUPPORTED else loaded is True

    def _wrapper(self):
        # Live Synottip exposes ticketWrapper.tickets and t.selections as MobX ObservableArrays
        # (Array.isArray === false, iterable with numeric length) and carries top-level w.isOTB.
        probe = '''() => {
          const roots = document.querySelectorAll('.ticket-main-wrapper');
          if (roots.length !== 1) return null;
          const toArr = v => Array.isArray(v)
            ? v
            : (v && typeof v[Symbol.iterator] === 'function' && typeof v.length === 'number' ? Array.from(v) : null);
          ''' + _FIBER_WALK_JS + '''
          const w = walkFiber(roots[0], mp => mp?.ticketWrapper != null ? mp.ticketWrapper : undefined);
          if (!w || w.activeTicketIndex !== 0) return null;
          if (w.isOTB !== undefined && typeof w.isOTB !== 'boolean') return null;
          const tickets = toArr(w.tickets);
          if (!tickets || tickets.length < 1) return null;
          const ticketSels = [];
          for (const t of tickets) {
            if (!t || typeof t.isLoggedUser !== 'boolean' || typeof t.isOTBSettingSet !== 'boolean') return null;
            const sels = toArr(t.selections);
            if (!sels) return null;
            ticketSels.push(sels);
          }
          const allLogged = tickets.every(t => t.isLoggedUser === true);
          const allGuest = tickets.every(t => t.isLoggedUser === false);
          if (!allLogged && !allGuest) return null;
          const anyOtb = w.isOTB === true || !tickets.every(t => t.isOTBSettingSet === false);
          const keys = [];
          for (const sels of ticketSels) {
            for (const s of sels) {
              if (!s || typeof s !== 'object') { keys.push(null); continue; }
              const errs = toArr(s.errors);
              const errsOk = errs ? errs.length === 0 : s.errors == null;
              if (!errsOk) { keys.push(null); continue; }
              if (typeof s.key === 'string' && s.key) { keys.push(s.key); continue; }
              if (s.id != null && s.gameId != null && s.fixtureId != null) {
                keys.push(['live', String(s.fixtureId), String(s.gameId), String(s.id)]);
              } else {
                keys.push(null);
              }
            }
          }
          return [allLogged, anyOtb, keys];
        }'''
        # Re-read the entire wrapper on each guard, without resolving a remote node first.
        result = _eval_page_js(self.driver, probe)
        if result is not _JS_UNSUPPORTED:
            return result
        roots = self.driver.query_all('.ticket-main-wrapper')
        return _evaluate(roots[0], probe) if len(roots) == 1 else None

    def _detect_bookmaker_logged_out(self, body_raw):
        del body_raw
        w = self._wrapper()
        if w and w[0] is False:
            return 'synottip_guest'
        return None

    def _read_logged_in_and_balance(self):
        w = self._wrapper()
        if not self._on_event() or not w or w[0] is not True:
            return False, None, None, None
        return True, None, None, '.ticket-main-wrapper'

    def prepare_leg(self, match_url, *args, fixture, **kwargs):
        match = self._event_pattern.fullmatch(match_url) if isinstance(match_url, str) else None
        if (not isinstance(fixture, str) or not re.fullmatch(r'[0-9]+', fixture)
                or not match or match[1] != fixture or self._event_id is not None):
            raise LiveExecutionForbiddenError('Unbound or repeated Synottip preparation')
        self._event_id = fixture
        kwargs.setdefault('allow_balance_below_stake', False)
        return super().prepare_leg(match_url, *args, **kwargs)

    def _find_selection_candidates(self, **kwargs):
        self._target = None
        return super()._find_selection_candidates(**kwargs)

    def _pick_matches_request(self, el, **kwargs):
        if (not self._target or not super()._pick_matches_request(el, **kwargs)
                or not self._on_event() or self._cookie_visible()
                or not self.check_session_health(record_audit=False).healthy
                or not self._is_betslip_clean_empty()[0]):
            return False
        return _evaluate(el, '''(e, key) => {
            ''' + _FIBER_WALK_JS + '''
            const foundKey = walkFiber(e, mp => mp?.oddKey != null ? mp.oddKey : undefined);
            const oddObj = walkFiber(e, mp => {
                for (const field of ['odd', 'odd1', 'oddX', 'odd2']) {
                    const o = mp?.[field];
                    if (o && typeof o === 'object' && o.key === key) return o;
                }
                return undefined;
            });
            const tips = e.querySelectorAll('[id^="tooltip_eventDetail_"]');
            const tipOk = tips.length === 0 || (tips.length === 1 && tips[0].id === 'tooltip_eventDetail_' + key);
            const suspOk = !oddObj || oddObj.isSuspended == null || oddObj.isSuspended === false;
            return e.isConnected && !e.closest('form,button,a') && e.classList.contains('selectable')
                && foundKey === key && tipOk && suspOk;
        }''', self._target[0]) is True

    def _read_betslip_payout_once(self):
        # One fresh snapshot per poll, including after blur. Keep the summary scoped to this ticket.
        snap = _eval_page_js(self.driver, '''sel => {
            ''' + _IS_VIS_JS + _UNIQUE_TEXT_JS + '''
            const roots = document.querySelectorAll('.ticket-main-wrapper');
            if (roots.length !== 1) return null;
            const root = roots[0];
            let payouts = root.querySelectorAll(sel);
            if (!payouts.length) payouts = document.querySelectorAll(sel);
            const direct = Array.from(payouts).filter(isVis);
            if (direct.length) return direct.length === 1 ? direct[0].innerText : null;
            const rows = Array.from(root.querySelectorAll('.ticket-summary-item')).filter(el =>
                isVis(el) && /^(eventuálna|možná)\\s+výhra$/i.test(uniqueText(el, '.label-text') || ''));
            if (rows.length !== 1) return null;
            return uniqueText(rows[0], '.fake-input .value') || uniqueText(rows[0], 'span.value')
                || uniqueText(rows[0], '.value');
        }''', ','.join(self._selectors.betslip_payout))
        if snap is not _JS_UNSUPPORTED:
            return parse_eur_cents(snap) if isinstance(snap, str) else None
        payout = BaseBrowserExecutionAdapter._read_betslip_payout_cents(self)
        if payout is not None:
            return payout
        root = self._betslip_root()
        if root is None:
            return None
        matching = [
            item for item in root.query_all('.ticket-summary-item')
            if item.is_visible() and _norm_ci(_text(item, '.label-text')) in ('eventuálna výhra', 'možná výhra')
        ]
        if len(matching) != 1:
            return None
        val = (_text(matching[0], '.fake-input .value')
               or _text(matching[0], 'span.value')
               or _text(matching[0], '.value'))
        return parse_eur_cents(val) if val else None

    def _read_betslip_payout_cents(self):
        # Atomic focus-check-and-blur on the verified active stake input (Betsys recalculates on blur).
        blurred = False
        before_payout = None
        stake_sel, stake_el, stake_err = self._locate_stake_input()
        if stake_el is not None and stake_err is None and self._stake_field_matches(stake_el, stake_sel):
            before_payout = self._read_betslip_payout_once()
            if _evaluate(stake_el, 'e => { if (document.activeElement === e) { e.blur(); return true; } return false; }') is True:
                blurred = True
        payout = self._read_betslip_payout_once()
        if not blurred:
            return payout
        if payout is not None and (before_payout is None or payout != before_payout):
            return payout
        waited_ms = 0
        while waited_ms < 400:
            step_ms = min(30, 400 - waited_ms)
            self._driver.wait_ms(step_ms)
            waited_ms += step_ms
            payout = self._read_betslip_payout_once()
            if payout is not None and (before_payout is None or payout != before_payout):
                return payout
            if before_payout is not None and payout == before_payout and waited_ms >= 240:
                return payout
        return payout

    def submit_leg(self, prepared_leg=None, *, dry_run=True, **kwargs):
        if (dry_run is not False or getattr(self, '_submit_trace', None) is None
                or self._last_owned_prepared is not prepared_leg
                or kwargs.get('leg') != 'LEG2'):
            raise LiveExecutionForbiddenError('Supervised broker required')
        return super().submit_leg(prepared_leg, dry_run=False, **kwargs)

    def cancel_leg_online(self, *args, **kwargs):
        raise LiveExecutionForbiddenError('Synottip preparation only')
