"""Tipos Betsys, provisional offline Playwright profile. Never submit, cancel or log out."""
import re

from ..journal import LiveExecutionForbiddenError
from ..readers.models import LedgerCreditProof, TicketIdCancelledProof, parse_eur_cents, parse_odds_decimal
from ..readers.selectors import TIPOS_SELECTORS as S
from ..state_machine import assert_offline_only
from ..storno import evaluate_storno_window
from .base import (ActiveSelectorMap, AnomalyCode, BaseBrowserExecutionAdapter, StornoResult,
                   StornoStatus, _clean_ticket_id, _resolve_expected_refund_cents)
from .driver import PlaywrightPageDriver

_EVENT = re.compile(r'https://tipkurz\.etipos\.sk/zapas/([0-9]+)c[a-zA-Z0-9]+')
_COOKIE = '#CybotCookiebotDialog button#CybotCookiebotDialogBodyButtonDecline[type="button"]'
_RATE = '.event-detail-page .event-detail-content div.rate-btn[data-test-role="rate"]'
_DETAIL = '[data-test-role="ticket-receipt"]'
_BALANCE = '[data-test-role="user-balance"]'
TIPOS_ACTIVE_SELECTORS = ActiveSelectorMap(
    bookmaker='Tipos', dom_source='Offline: tools/e2e/mock_bookmakers.py + readers/fixtures/bookmaker_pages.py',
    balance_display=(_BALANCE,), logged_out_indicators=('[data-test-role="login"]', '[data-test-role="guest"]'),
    guest_text_markers=('Prihlásiť', 'Prihlásiť sa', 'Platnosť prihlásenia vypršala'),
    selection_candidates=(_RATE,), betslip_wrapper=S.betslip_wrapper, betslip_leg=S.betslip_leg,
    betslip_selection=S.betslip_selection, betslip_match=S.betslip_match, betslip_odds=S.betslip_odds,
    betslip_suspended=S.betslip_suspended, betslip_empty_markers=S.betslip_empty_markers,
    betslip_empty_texts=S.betslip_empty_texts, require_empty_marker_before_pick=True,
    betslip_count=S.betslip_count, betslip_stake_input=S.betslip_stake_input,
    betslip_payout=S.betslip_payout, stake_cap_banner=S.stake_cap_banner,
    submit_button=('button[type="button"][data-test-role="summary__submit"]',),
    ticket_receipt=(_DETAIL,), open_ticket_row=(_DETAIL,), storno_countdown=(','.join(S.storno_countdown),),
    storno_button=('button[type="button"][data-test-role="ticket__storno"]',),
    ledger_credit_row=('[data-test-role="ledger__credit-row"]',),
    unsafe_action_selectors=(*S.unsafe_action_selectors, '[data-test-role="logout"]'),
)


def _text(root, selector):
    els = root.query_all(selector)
    return els[0].inner_text().strip() if len(els) == 1 and els[0].is_visible() else None


def _timestamp(value):
    return float(value) if re.fullmatch(r'[0-9]{1,12}(?:\.[0-9]+)?', value or '') else 0


class TiposAdapter(BaseBrowserExecutionAdapter):
    BOOKMAKER = 'Tipos'

    def __init__(self, page_or_driver, **kwargs):
        super().__init__(page_or_driver, bookmaker=self.BOOKMAKER, selectors=TIPOS_ACTIVE_SELECTORS, **kwargs)
        if not isinstance(self.driver, PlaywrightPageDriver):
            raise LiveExecutionForbiddenError('Tipos requires offline Playwright')
        self._page = self.driver.raw_page
        self._offline()
        self._blocked = False
        self._page.on('response', self._response)
        self._target = None

    def _response(self, response):
        if response.status >= 300:
            self._blocked = True

    def _offline(self, dry_run=True):
        assert_offline_only()
        if dry_run is not True or self._page.evaluate('navigator.onLine') is not False:
            raise LiveExecutionForbiddenError('Tipos is offline dry-run only')

    def _wrapper(self):
        # Same affirmative OTB-off requirement as tools/prefill.js, even when logged in.
        return self._page.evaluate('''() => {
          const roots = document.querySelectorAll('.ticket-main-wrapper');
          if (roots.length !== 1) return null;
          const f = Object.keys(roots[0]).filter(k=>k.startsWith('__reactFiber$'));
          const w = f.length===1 && roots[0][f[0]]?.memoizedProps?.ticketWrapper;
          if (w?.activeTicketIndex!==0 || w.tickets?.length!==1) return null;
          const t = w.tickets[0];
          if (!Array.isArray(t?.selections)) return null;
          return [t.isLoggedUser, t.isOTBSettingSet, t.selections.map(s=>s.key)];
        }''')

    def _detect_bookmaker_logged_out(self, body_raw):
        wrapper = self._wrapper()
        if wrapper and wrapper[0] is False:
            return 'tipos_guest'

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
        xy, error = super()._prepare_click_target(el)
        if error or hasattr(el, 'assert_hit_target'):
            return xy, error
        # R24 predates the shared hit guard. Never accept blind coordinates.
        if not el._locator.evaluate('''e => { const r=e.getBoundingClientRect();
            return e.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2)); }'''):
            return None, 'tipos_hit_target_blocked'
        return xy, None

    def prepare_leg(self, match_url, *args, **kwargs):
        self._offline()
        if not _EVENT.fullmatch(match_url) or self._blocked:
            raise LiveExecutionForbiddenError('blocked or unsupported Tipos event')
        self._target = None
        kwargs['clear_betslip_if_non_empty'] = False
        return super().prepare_leg(match_url, *args, **kwargs)

    def clear_betslip(self, **kwargs):
        return self._is_betslip_clean_empty()[0]

    def _is_betslip_clean_empty(self):
        w = self._wrapper()
        if not w or w[0] is not True or w[1] is not False or w[2]:
            return False, 'unsafe_ticket_wrapper'
        return super()._is_betslip_clean_empty()

    def _find_selection_candidates(self, *, market, selection, market_id, selection_id, event_name):
        event = _EVENT.fullmatch(self.driver.url)
        if (not event or not event_name or not market or not selection
                or not all(re.fullmatch('[0-9]+', x or '') for x in (market_id, selection_id))
                or _text(self.driver, '.event-detail-title') != event_name):
            return None, []
        cookies = self.driver.query_all(_COOKIE)
        if cookies:
            if (len(cookies) != 1 or cookies[0].inner_text().strip() != 'Odmietnuť'
                    or self._prepare_click_target(cookies[0])[1]):
                return None, []
            cookies[0].click(timeout_ms=1000)
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        try:
            self._page.locator(_RATE).first.wait_for(state='attached', timeout=self._action_timeout_s * 1000)
        except PlaywrightTimeout:
            return None, []
        if not self._is_betslip_clean_empty()[0]:
            return None, []
        teams = event_name.replace(' – ', ' - ').split(' - ')
        label = selection
        if len(teams) == 2 and selection in ('1', '2', 'X'):
            label = {'1': teams[0], '2': teams[1], 'X': 'Remíza'}[selection]
        key_pattern = rf'{event[1]}-0-[0-9]+(?:d{market_id})?-{market_id}_{selection_id}'
        candidates = []
        for el in self.driver.query_all(_RATE):
            if not el.is_visible():
                continue
            key = el._locator.evaluate('''e => {
              const f=Object.keys(e).filter(k=>k.startsWith('__reactFiber$'));
              const key=f.length===1 && e[f[0]]?.memoizedProps?.oddKey;
              const tips=e.querySelectorAll('[id^="tooltip_eventDetail_"]');
              return tips.length===1 && tips[0].id==='tooltip_eventDetail_'+key ? key : null;
            }''')
            if not isinstance(key, str) or not re.fullmatch(key_pattern, key):
                continue
            if (not el._locator.evaluate('''(e,market)=>e.classList.contains("selectable") &&
                    e.parentElement.firstElementChild.innerText.trim()===market''', market)
                    or _text(el, ':scope > div:first-child') != label or not self._read_candidate_odds(el)):
                return None, []
            candidates.append(el)
            self._target = (key, event_name, market, label, selection, selection_id)
        return _RATE, candidates

    def _read_candidate_odds(self, el):
        return parse_odds_decimal(_text(el, ':scope > div:nth-child(2)'))

    def _read_betslip_leg_info(self, leg_el):
        info = super()._read_betslip_leg_info(leg_el)
        w = self._wrapper()
        if (not self._target or not w or w[0] is not True or w[1] is not False or w[2] != [self._target[0]]
                or _text(leg_el, '.event-name') != self._target[1]
                or _text(leg_el, '.game-name > span:first-child') != self._target[2]
                or _text(leg_el, '.game-name > span:last-child') != 'Tip: ' + self._target[3]):
            info['suspended'] = True
        info['live_odds'] = parse_odds_decimal(_text(leg_el, '.tip-rate'))
        return info

    def _verify_betslip_leg_matches(self, leg_info, *, selection, selection_id):
        return bool(self._target and not leg_info['suspended'] and self._target[4:] == (selection, selection_id))

    def submit_leg(self, prepared_leg, *, dry_run=True, **kwargs):
        self._offline(dry_run)
        return super().submit_leg(prepared_leg, dry_run=True, **kwargs)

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
        cents = parse_eur_cents(_text(row, '[data-field="stake"]'))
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

    def _bind_ticket(self, ticket_id, accepted_at, kwargs):
        if not isinstance(ticket_id, str) or _clean_ticket_id(ticket_id) != ticket_id:
            raise ValueError('exact ticket ID required')
        self._accepted = accepted_at
        self._refund = _resolve_expected_refund_cents(expected_refund_cents=kwargs.get('expected_refund_cents'),
            expected_stake_cents=kwargs.get('expected_stake_cents'), expected_stake_eur=kwargs.get('expected_stake_eur'))

    def cancel_leg_online(self, ticket_id, *, accepted_at=None, event_start_at=None, is_live=False,
                          is_virtual=False, is_mixed=False, now_ts=None, dry_run=True, **kwargs):
        self._offline(dry_run)
        self._bind_ticket(ticket_id, accepted_at, kwargs)
        now = self._now(now_ts)
        win = evaluate_storno_window(self.bookmaker, accepted_at, now, event_start_at=event_start_at)
        if (any(flag is not False for flag in (is_live, is_virtual, is_mixed)) or event_start_at is None
                or not win.eligible or not win.remaining_sec or not accepted_at or not accepted_at <= now < event_start_at):
            return StornoResult(StornoStatus.STORNO_FAILED, self.bookmaker, ticket_id, True, False, now,
                                reason='unsafe_storno_window_or_type', anomaly_code=AnomalyCode.STORNO_FAILED)
        return super().cancel_leg_online(ticket_id, accepted_at=accepted_at, event_start_at=event_start_at,
                                         now_ts=now, dry_run=True, **kwargs)

    def query_ticket_status(self, ticket_id, *, accepted_at=None, **kwargs):
        self._offline()
        self._bind_ticket(ticket_id, accepted_at, kwargs)
        self._proof = None
        return super().query_ticket_status(ticket_id, accepted_at=accepted_at, **kwargs)

    def _extract_ticket_id_cancelled_proof(self, ticket_id, *, observed_at):
        _, rows = self._find_exact_ticket_rows(ticket_id)
        if not rows or rows[0].get_attribute('data-status') != 'cancelled':
            return None
        row = rows[0]
        ref = (row.get_attribute('data-cancellation-ref') or '').strip()
        at = _timestamp(row.get_attribute('data-cancelled-at'))
        if (not ref or not self._accepted or not 0 < self._accepted <= at <= observed_at
                or row.get_attribute('data-stake-cents') != str(self._refund)):
            return None
        self._proof = TicketIdCancelledProof(ticket_id, self.bookmaker, ref, at)
        return self._proof

    def _extract_ledger_credit_proof(self, ticket_id, *, observed_at):
        rows = [r for r in self.driver.query_all(self.selectors.ledger_credit_row[0])
                if r.get_attribute('data-ticket-id') == ticket_id]
        if not self._proof or len(rows) != 1:
            return None
        row = rows[0]
        entry = (row.get_attribute('data-ledger-entry-id') or '').strip()
        at = _timestamp(row.get_attribute('data-confirmed-at'))
        if (not row.is_visible() or not entry or entry == self._proof.cancellation_ref
                or not self._proof.cancelled_at <= at <= observed_at or row.get_attribute('data-direction') != 'credit'
                or row.get_attribute('data-currency') != 'EUR' or row.get_attribute('data-refunded-cents') != str(self._refund)
                or row.inner_text().strip() != 'Storno e-tiketu'):
            return None
        return LedgerCreditProof(ticket_id, self.bookmaker, entry, self._refund, at)
