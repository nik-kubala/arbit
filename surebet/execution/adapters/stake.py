"""Stake simulator only. No real country, live URL, submit or online storno."""
import re
from decimal import Decimal
from fractions import Fraction

from ..adapter import CancelTicketRequest
from ..journal import LiveExecutionForbiddenError
from ..readers.models import parse_eur_cents, parse_odds_decimal
from ..readers.selectors import STAKE_SELECTORS as R
from .base import (ActiveSelectorMap, AnomalyCode, BaseBrowserExecutionAdapter, PilotLockError,
                   StornoResult, StornoStatus, _is_unsafe_control, _norm_ci)
from .driver import ActiveCdpPageDriver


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

    def _offline_session_document(self, current: str, reported: str) -> bool:
        # This simulator forces its dedicated context offline and accepts only
        # the exact portless localhost fixture selected by prepare_leg.
        return current == reported == self._url and _FIXTURE.fullmatch(current) is not None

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

    def reread_accepted_ticket(self, reread_request, *, audit=None, now_ts=None):
        del reread_request, audit, now_ts
        from ..readers.accepted_ticket_reread import AcceptedTicketRereadResult, RereadStatus
        return AcceptedTicketRereadResult(
            status=RereadStatus.UNCERTAIN_HALT,
            halt_required=True,
            reason_code='history_reread_unverified',
            bookmaker=self.BOOKMAKER,
        )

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


_STAKE_MATCH_URL = re.compile(r'https://stake\.com/sports/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+){1,8}/?')
_STAKE_FIXTURE_ID = re.compile(r'[A-Za-z0-9_.:-]{1,128}')
_STAKE_EUR_TEXT = re.compile(r'(?:[0-9]+(?:[.,][0-9]{2})?\s*(?:€|EUR)|€\s*[0-9]+(?:[.,][0-9]{2})?)')
_STAKE_DRY_RUN_LOGOUT_SELECTORS: tuple[str, ...] = (
    '[data-testid="login-link"]',
    '[data-testid="register-link"]',
)
STAKE_DRY_RUN_SELECTORS = ActiveSelectorMap(
    bookmaker=R.bookmaker,
    dom_source='Live R27 match page probe + R18 betslip selectors',
    logged_in_indicators=(
        '[data-testid="user-dropdown-toggle"]',
        '[data-testid="wallet-button"]',
    ),
    logged_out_indicators=_STAKE_DRY_RUN_LOGOUT_SELECTORS,
    guest_text_markers=R.guest_markers,
    selection_candidates=('[data-testid="fixture-outcome"]',),
    betslip_wrapper=R.betslip_wrapper,
    betslip_leg=R.betslip_leg[:2],  # Exclude betslip-odds-payout (odds-only element).
    betslip_match=R.betslip_match,
    betslip_selection=R.betslip_selection,
    betslip_odds=R.betslip_odds,
    betslip_suspended=R.betslip_suspended,
    betslip_empty_markers=R.betslip_empty_markers,
    betslip_empty_texts=R.betslip_empty_texts,
    require_empty_marker_before_pick=True,
    betslip_count=R.betslip_count,
    betslip_remove_marker=R.betslip_remove_marker,
    betslip_stake_input=R.betslip_stake_input,
    betslip_payout=R.betslip_payout,
    stake_cap_banner=R.stake_cap_banner,
    submit_button=('[data-testid="betslip-place-bet"]',),
    ticket_receipt=R.ticket_receipt,
    open_ticket_row=R.open_ticket_row,
    unsafe_action_selectors=R.unsafe_action_selectors,
)


class StakeDryRunAdapter(BaseBrowserExecutionAdapter):
    """Preparation-only CDP adapter for Stake. Never submit, cancel, or bypass logged-out gates."""

    BOOKMAKER = R.bookmaker
    _event_pattern = _STAKE_MATCH_URL

    def __init__(self, driver, **kwargs):
        if not isinstance(driver, ActiveCdpPageDriver):
            raise TypeError('Expected managed CDP slot')
        super().__init__(driver, bookmaker=self.BOOKMAKER, selectors=STAKE_DRY_RUN_SELECTORS, **kwargs)
        self._event_id = self._match_url = self._target = None

    def _on_event(self):
        return bool(self._match_url is not None and self.driver.url == self._match_url)

    def _logout_visible(self):
        return any(
            el.is_visible()
            for sel in _STAKE_DRY_RUN_LOGOUT_SELECTORS
            for el in self.driver.query_all(sel)
        )

    def _detect_bookmaker_logged_out(self, body_raw):
        del body_raw
        if self._logout_visible():
            return 'stake_logged_out'
        return None

    def _read_logged_in_and_balance(self):
        if not self._on_event() or self._logout_visible():
            return False, None, None, None
        return super()._read_logged_in_and_balance()

    def clear_betslip(self, **kwargs):
        return self._is_betslip_clean_empty()[0]

    def prepare_leg(self, match_url, *args, fixture, **kwargs):
        if (not isinstance(match_url, str) or not self._event_pattern.fullmatch(match_url)
                or not isinstance(fixture, str) or not _STAKE_FIXTURE_ID.fullmatch(fixture)
                or self._event_id is not None):
            raise LiveExecutionForbiddenError('Unbound or repeated Stake preparation')
        self._event_id = fixture
        self._match_url = match_url
        self._target = None
        kwargs.setdefault('allow_balance_below_stake', False)
        return super().prepare_leg(match_url, *args, **kwargs)

    @staticmethod
    def _candidate_name(el):
        return _text(el, ('[data-testid="outcome-button-name"]',))

    @staticmethod
    def _candidate_odds(el):
        raw = _text(el, ('[data-testid="fixture-odds"]',))
        return parse_odds_decimal(raw) if raw else None

    def _find_selection_candidates(self, *, market, selection, selection_id=None, market_id=None, event_name=None):
        self._target = None
        if (not self._on_event() or self._logout_visible()
                or not all(isinstance(v, str) and v.strip() for v in (event_name, market, selection, market_id, selection_id))
                or not self._is_betslip_clean_empty()[0]):
            return None, []
        selector = '[data-testid="fixture-outcome"]'
        matches = []
        for el in self.driver.query_all(selector):
            if not el.is_visible():
                continue
            if (el.get_attribute('data-fixture-id') != self._event_id
                    or el.get_attribute('data-market-id') != market_id
                    or el.get_attribute('data-selection-id') != selection_id):
                continue
            if (el.get_attribute('data-phase') not in (None, 'prematch')
                    or el.get_attribute('data-status') not in (None, 'open')
                    or (el.get_attribute('data-suspended') or '').strip().lower() == 'true'
                    or not el.is_enabled() or _is_unsafe_control(el)):
                return selector, []
            name = self._candidate_name(el)
            odds = self._candidate_odds(el)
            if not name or _norm_ci(name) != _norm_ci(selection) or odds is None:
                return selector, []
            matches.append(el)
        if len(matches) == 1:
            self._target = (self._event_id, market_id, selection_id, event_name, market, selection)
        return selector, matches

    def _pick_matches_request(self, el, **kwargs):
        return bool(
            self._target
            and super()._pick_matches_request(el, **kwargs)
            and self._on_event()
            and not self._logout_visible()
            and self.check_session_health(record_audit=False).healthy
            and self._is_betslip_clean_empty()[0]
            and el.get_attribute('data-fixture-id') == self._target[0]
            and el.get_attribute('data-market-id') == self._target[1]
            and el.get_attribute('data-selection-id') == self._target[2]
            and el.get_attribute('data-phase') in (None, 'prematch')
            and el.get_attribute('data-status') in (None, 'open')
            and _norm_ci(self._candidate_name(el)) == _norm_ci(self._target[5])
        )

    def _read_candidate_odds(self, el):
        if not self._target or not self._on_event():
            return None
        return self._candidate_odds(el)

    def _locate_stake_input(self):
        selector, field, error = super()._locate_stake_input()
        if field and (not self._on_event() or field.get_attribute('readonly') is not None
                      or (field.get_attribute('type') or 'text').lower() not in ('text', 'number', 'tel')):
            return selector, None, 'unsafe_stake_input'
        return selector, field, error

    def _read_betslip_payout_cents(self):
        root = self._betslip_root()
        if not self._on_event() or root is None:
            return None
        # Strictly exclude [data-testid="betslip-odds-payout"] (odds only) and require EUR formatting.
        selector = ','.join(R.betslip_payout)
        vis = [el for el in root.query_all(selector) if el.is_visible()]
        if len(vis) != 1:
            return None
        raw = (vis[0].inner_text() or '').strip()
        if vis[0].get_attribute('data-currency') == 'EUR':
            return parse_eur_cents(raw)
        return parse_eur_cents(raw) if _STAKE_EUR_TEXT.fullmatch(raw) else None

    def _read_betslip_leg_info(self, leg_el):
        info = super()._read_betslip_leg_info(leg_el)
        if not self._target or not self._on_event():
            info.update(suspended=True, live_odds=None)
            return info
        fid, mid, sid, event_name, _market, selection = self._target
        if (leg_el.get_attribute('data-fixture-id') != fid
                or leg_el.get_attribute('data-market-id') != mid
                or leg_el.get_attribute('data-selection-id') != sid
                or (leg_el.get_attribute('data-phase') not in (None, 'prematch'))
                or (leg_el.get_attribute('data-status') not in (None, 'open'))
                or _norm_ci(info.get('match_text')) != _norm_ci(event_name)
                or _norm_ci(info.get('selection_text')) != _norm_ci(selection)):
            info.update(suspended=True, live_odds=None)
        else:
            info['selection_id'] = sid
        return info

    def _verify_betslip_leg_matches(self, leg_info, *, selection, selection_id):
        return bool(
            self._target
            and not leg_info.get('suspended')
            and leg_info.get('selection_id') == selection_id
            and self._target[2] == selection_id
            and _norm_ci(self._target[5]) == _norm_ci(selection)
        )

    def submit_leg(self, *args, **kwargs):
        raise LiveExecutionForbiddenError('Stake preparation only')

    def cancel_leg_online(self, *args, **kwargs):
        raise LiveExecutionForbiddenError('Stake preparation only')
