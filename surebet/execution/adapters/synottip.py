"""Synottip offline only. R18 betslip; authenticated and offer controls provisional."""
import re
from decimal import Decimal

from ..readers.models import TicketReadStatus
from ..readers.selectors import SYNOTTIP_SELECTORS as R
from .base import (ActiveSelectorMap, AnomalyCode, BaseBrowserExecutionAdapter, PilotLockError,
                   StornoResult, StornoStatus, _contains_exact_ticket_id, _is_unsafe_control)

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
        kwargs['clear_betslip_if_non_empty'] = False
        kwargs['allow_balance_below_stake'] = False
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
        if len(visible) != 1:
            return None
        tid = visible[0].get_attribute('data-ticket-id')
        receipt = super()._inspect_receipt_modal()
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
