"""Stake simulator only. No real country, live URL, submit or online storno."""
import re
from decimal import Decimal
from fractions import Fraction

from ..adapter import CancelTicketRequest
from ..readers.selectors import STAKE_SELECTORS as R
from .base import (ActiveSelectorMap, AnomalyCode, BaseBrowserExecutionAdapter, PilotLockError,
                   StornoResult, StornoStatus, _is_unsafe_control)


_SCALE = {'BTC': 8, 'ETH': 18, 'USDT': 6}
_FIXTURE = re.compile(r'http://localhost/sports/(fixture-[0-9]+)')
_PICK = 'button[type="button"][data-testid="fixture-outcome"]'
_SESSION = 'body[data-session="active"][data-locale="x-stake-test"][data-jurisdiction="TEST"]'


def _decimal(text, places):
    if not isinstance(text, str) or not re.fullmatch(rf'[0-9]{{1,16}}(?:\.[0-9]{{1,{places}}})?', text):
        return None
    return Decimal(text) or None


def _native_amount(text, currency):
    return _decimal(text, _SCALE[currency])


def _one(root, selectors):
    matches = [el for el in root.query_all(','.join(selectors)) if el.is_visible()]
    return matches[0] if len(matches) == 1 else None


def _text(root, selectors):
    el = _one(root, selectors)
    return el.inner_text().strip() if el else ''


class StakeAdapter(BaseBrowserExecutionAdapter):
    """Use a dedicated blank Playwright context with local fixture routing only."""

    BOOKMAKER = 'Stake'

    def __init__(self, page, *, locale=None, jurisdiction=None, currency=None, eur_per_unit=None,
                 audit=None, action_timeout_s=.35, poll_interval_s=.01):
        if locale != 'x-stake-test' or jurisdiction != 'TEST':
            raise PilotLockError('Stake requires a synthetic jurisdiction and locale')
        rate = _decimal(eur_per_unit, 18)
        if currency not in _SCALE or rate is None:
            raise ValueError('unsupported Stake native currency or exact EUR quote')
        if page.url != 'about:blank' or page.context.pages != [page]:
            raise PilotLockError('Stake requires a dedicated blank fixture context')
        page.context.set_offline(True)
        self._currency = currency
        self._rate = Fraction(rate)
        self._url = ''
        self._target = None
        super().__init__(page, audit=audit, action_timeout_s=action_timeout_s, poll_interval_s=poll_interval_s)

    def _default_selector_map(self):
        return ActiveSelectorMap(
            bookmaker=self.BOOKMAKER, dom_source='synthetic localhost only',
            logged_in_indicators=(f'{_SESSION}[data-currency="{self._currency}"]',),
            guest_text_markers=R.guest_markers, selection_candidates=(_PICK,),
            betslip_wrapper=(','.join(R.betslip_wrapper),), betslip_leg=(','.join(R.betslip_leg[:2]),),
            betslip_empty_markers=R.betslip_empty_markers, betslip_empty_texts=R.betslip_empty_texts,
            require_empty_marker_before_pick=True, betslip_count=R.betslip_count,
            betslip_remove_marker=R.betslip_remove_marker, stake_cap_banner=R.stake_cap_banner,
            betslip_stake_input=(','.join(R.betslip_stake_input),), betslip_payout=R.betslip_payout,
            submit_button=('button[data-testid="fixture-submit"]',), ticket_receipt=R.ticket_receipt)

    def _in_fixture(self):
        return (self._driver.url == self._url and bool(self._url)
                and _one(self._driver, self._selectors.logged_in_indicators) is not None)

    def _detect_bookmaker_logged_out(self, body_raw):
        return None if self._in_fixture() else 'outside_synthetic_stake_fixture'

    def prepare_leg(self, match_url, *args, **kwargs):
        self._target = None
        self._url = match_url if isinstance(match_url, str) and _FIXTURE.fullmatch(match_url) else ''
        return super().prepare_leg(self._url, *args, **kwargs)

    def _prepare_click_target(self, el):
        if not self._in_fixture():
            return None, 'outside_synthetic_stake_fixture'
        xy, error = super()._prepare_click_target(el)
        # R24 lacks the shared driver's hit-test. Never use coordinates to click.
        if not error and not hasattr(el, 'assert_hit_target'):
            if not el._locator.evaluate('''el => {
                const r = el.getBoundingClientRect();
                return el.contains(document.elementFromPoint(r.x+r.width/2, r.y+r.height/2));
            }'''):
                return None, 'hit_target_blocked'
        return xy, error

    def _dismiss_help(self):
        dialogs = [d for d in self._driver.query_all('dialog,[role="dialog"],[aria-modal="true"]') if d.is_visible()]
        if not dialogs:
            return True
        if len(dialogs) != 1 or dialogs[0].get_attribute('data-testid') != 'fixture-help':
            return False
        close = _one(dialogs[0], ('button[type="button"][data-testid="dismiss-help"]',))
        if not close or close.inner_text().strip() != 'Close' or _is_unsafe_control(close):
            return False
        if self._prepare_click_target(close)[1]:
            return False
        close.click()
        return not dialogs[0].is_visible() and self.check_session_health(record_audit=False).healthy

    def _identity(self, el):
        return (el.get_attribute('data-fixture-id'), el.get_attribute('data-market-id'),
                el.get_attribute('data-selection-id'), el.get_attribute('data-market'),
                _text(el, R.betslip_match), _text(el, R.betslip_selection))

    def _odds(self, el):
        if (not self._target or self._identity(el) != self._target or el.get_attribute('data-phase') != 'prematch'
                or el.get_attribute('data-status') != 'open' or el.get_attribute('data-suspended') == 'true'
                or any(child.is_visible() for child in el.query_all(','.join(R.betslip_suspended)))):
            return None
        return _decimal(_text(el, R.betslip_odds), 8)

    def _find_selection_candidates(self, *, market, selection, selection_id=None, market_id=None, event_name=None):
        self._target = (_FIXTURE.fullmatch(self._url)[1], market_id, selection_id, market, event_name, selection)
        if not all(self._target) or not self._in_fixture() or not self._dismiss_help():
            return _PICK, []
        matches = [el for el in self._driver.query_all(_PICK) if el.is_visible() and self._identity(el) == self._target]
        if len(matches) == 1 and (_is_unsafe_control(matches[0]) or not self._odds(matches[0])):
            return _PICK, []
        return _PICK, matches

    def _read_candidate_odds(self, el):
        return self._odds(el)

    def _read_betslip_leg_info(self, leg_el):
        odds = self._odds(leg_el)
        return dict(selection_id=leg_el.get_attribute('data-selection-id'), live_odds=odds,
                    suspended=odds is None, match_text=_text(leg_el, R.betslip_match),
                    selection_text=_text(leg_el, R.betslip_selection), full_text=leg_el.inner_text())

    def _locate_stake_input(self):
        selector, field, error = super()._locate_stake_input()
        if not error and (not self._in_fixture() or field.get_attribute('data-currency') != 'EUR'):
            return selector, None, 'not_synthetic_eur_input'
        return selector, field, error

    def _read_betslip_payout_cents(self):
        root = _one(self._driver, R.betslip_wrapper)
        if not root or not self._in_fixture():
            return None
        row = _one(root, self._selectors.betslip_leg)
        odds = self._odds(row) if row else None
        field = _one(root, R.betslip_stake_input)
        payout = _one(root, R.betslip_payout)
        if (not odds or not field or not payout or field.get_attribute('data-currency') != 'EUR'
                or payout.get_attribute('data-currency') != 'EUR'):
            return None
        amount = field.input_value()
        if not re.fullmatch('[1-9][0-9]{0,15}', amount):
            return None
        total = _decimal(payout.inner_text(), 2)
        if not total or Fraction(total) != int(amount) * Fraction(odds):
            return None
        # Reject any lost or extra atomic unit, independently of Decimal's ambient precision.
        for name, euros in [('native-stake', int(amount)), ('native-payout', Fraction(total))]:
            el = _one(root, (f'[data-testid="{name}"]',))
            if not el or el.get_attribute('data-currency') != self._currency:
                return None
            value = _native_amount(el.inner_text(), self._currency)
            if value is None or Fraction(value) * self._rate != euros:
                return None
        return int(Fraction(total) * 100)

    def _locate_submit_button(self):
        if self._read_betslip_payout_cents() is None:
            return None, None, 'unverified_stake_or_payout'
        return super()._locate_submit_button()

    def _inspect_receipt_modal(self):
        if not self._in_fixture():
            return None
        el = _one(self._driver, R.ticket_receipt)
        ticket = el.get_attribute('data-ticket-id') if el else None
        if ticket and re.fullmatch(r'[A-Za-z0-9_-]{1,80}', ticket):
            return {'ticket_id': ticket}
        return None

    def submit_leg(self, prepared_leg, *, dry_run=True, **kwargs):
        if dry_run is not True:
            raise PilotLockError('Stake is offline dry-run only')
        return super().submit_leg(prepared_leg, dry_run=True, **kwargs)

    def clear_betslip(self, **kwargs):
        return False

    def query_ticket_status(self, *args, **kwargs):
        raise PilotLockError('Stake has no ticket navigation')

    def cancel_leg_online(self, ticket_id, *, dry_run=True, audit=None, leg=None, now_ts=None, **kwargs):
        if dry_run is not True:
            raise PilotLockError('no_online_storno')
        if isinstance(ticket_id, CancelTicketRequest):
            ticket_id = ticket_id.ticket_id
        seq = self._record_audit(audit=audit, leg=leg, state='STORNO', action='error',
                                 outcome='no_online_storno', error_code=AnomalyCode.STORNO_FAILED.value)
        return StornoResult(StornoStatus.STORNO_FAILED, self.BOOKMAKER, ticket_id, True, False,
                            self._now(now_ts), reason='no_online_storno',
                            anomaly_code=AnomalyCode.STORNO_FAILED, audit_step_seq=seq)
