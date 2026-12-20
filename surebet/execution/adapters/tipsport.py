"""Tipsport SK single, offline Phase B. No production registration.

execution/storno.py: conditional online cancellation, at least 30 s if activated,
not a fixed deadline. Never infer activation from elapsed time or a receipt.
Authenticated controls are provisional; only the guest offer/row has R18 evidence.
"""
import math
import re
from decimal import Decimal

from ..adapter import CancelTicketRequest
from ..journal import LiveExecutionForbiddenError
from ..readers.models import parse_eur_cents, parse_odds_decimal
from ..readers.selectors import TIPSPORT_SELECTORS as R
from .base import (ActiveSelectorMap, AdapterPrepareStatus, AnomalyCode, BaseBrowserExecutionAdapter,
                   PilotLockError, StornoResult, StornoStatus, _clean_ticket_id, _is_unsafe_control)
from .driver import ActiveCdpPageDriver, BrowserDriverError

_MATCH = re.compile(r'https://www\.tipsport\.sk/kurzy/zapas/[\w-]+/([0-9]+)(?:/co-sa-tipuje)?/?')
_PRICE = re.compile(r'[0-9]+\.[0-9]{2}')

TIPSPORT_ACTIVE_SELECTORS = ActiveSelectorMap(
    bookmaker=R.bookmaker, dom_source='R18 guest + provisional offline authenticated controls',
    logged_in_indicators=('header[data-logged-in="true"]',),
    balance_display=('header[data-logged-in="true"] [data-atid="account-balance"]',),
    guest_text_markers=R.guest_markers,
    selection_candidates=('[data-id][data-event-id][data-atid^="content||ODD||"]',),
    betslip_wrapper=R.betslip_wrapper, betslip_leg=R.betslip_leg,
    betslip_suspended=R.betslip_suspended, betslip_empty_markers=R.betslip_empty_markers,
    betslip_empty_texts=R.betslip_empty_texts, betslip_count=R.betslip_count,
    betslip_remove_marker=R.betslip_remove_marker, require_empty_marker_before_pick=True,
    betslip_stake_input=R.betslip_stake_input, betslip_payout=R.betslip_payout,
    stake_cap_banner=R.stake_cap_banner, submit_button=('[data-atid="btnSubmit"]',),
    ticket_receipt=R.ticket_receipt, open_ticket_row=R.open_ticket_row,
    storno_button=('button[data-atid="btnStorno"]',),
    storno_countdown=R.storno_countdown, ledger_credit_row=R.ledger_credit_row,
    unsafe_action_selectors=R.unsafe_action_selectors,
)


def _click_errors():
    # R24 Playwright propagates its own errors; CDP-only installations need no Playwright.
    try:
        from playwright.sync_api import Error as PlaywrightError
    except ImportError:
        return (BrowserDriverError,)
    return BrowserDriverError, PlaywrightError


class TipsportSKAdapter(BaseBrowserExecutionAdapter):
    BOOKMAKER = R.bookmaker

    def _default_selector_map(self):
        return TIPSPORT_ACTIVE_SELECTORS

    def prepare_leg(self, match_url, *args, **kwargs):
        match = _MATCH.fullmatch(match_url) if isinstance(match_url, str) else None
        self._fixture = match[1] if match else None
        self._pick = None
        # Route invalid targets through the base URL audit without retaining an untrusted URL.
        return super().prepare_leg(match_url if match else '', *args, **kwargs)

    def _same_match(self):
        match = _MATCH.fullmatch(self._driver.url)
        return match is not None and match[1] == getattr(self, '_fixture', None)

    def _dismiss_known(self):
        for root, label in (('#tp-cookie', 'Odmietnuť všetko'), ('#tp-promo', 'NEMÁM ZÁUJEM')):
            visible = [e for e in self._driver.query_all(root) if e.is_visible()]
            if not visible:
                continue
            buttons = visible[0].query_all('button[type="button"]:not(form button)')
            if (len(visible) != 1 or len(buttons) != 1 or buttons[0].inner_text().strip() != label
                    or _is_unsafe_control(buttons[0]) or not buttons[0].is_enabled()):
                return False
            try:
                buttons[0].click(timeout_ms=int(self._action_timeout_s * 1000))
            except _click_errors():
                return False
            if any(e.is_visible() for e in self._driver.query_all(root)):
                return False
        return True

    def _find_selection_candidates(self, *, market, selection, selection_id=None, market_id=None, event_name=None):
        if (not self._same_match() or not event_name or not market or not selection
                or not all(re.fullmatch('[0-9]+', i or '') for i in (selection_id, market_id))
                or not self._dismiss_known() or not self._is_betslip_clean_empty()[0]):
            return None, []
        css = f'[data-id="{selection_id}"][data-event-id="{market_id}"]'
        els = self._driver.query_all(css)
        if len(els) != 1:
            return css, []
        el = els[0]
        lines = el.inner_text().splitlines()
        if (not el.is_visible() or _is_unsafe_control(el) or len(lines) != 2 or lines[0] != selection
                or not _PRICE.fullmatch(lines[1]) or Decimal(lines[1]) <= 1):
            return css, []
        key = f'{selection_id}||{market_id}||{lines[1]}||{self._fixture}'
        if el.get_attribute('data-atid') != 'content||ODD||' + key:
            return css, []
        self._pick = (key, event_name, f'{market}: {selection}', lines[1])
        return css, els

    def _read_candidate_odds(self, el):
        key, _, _, price = self._pick
        if not self._same_match() or el.get_attribute('data-atid') != 'content||ODD||' + key:
            raise BrowserDriverError('Tipsport selection changed')
        return Decimal(price)

    def _read_betslip_leg_info(self, leg_el):
        info = super()._read_betslip_leg_info(leg_el)
        if not getattr(self, '_pick', None):
            info.update(suspended=True, live_odds=None)
            return info
        key, event, label, price = self._pick
        if (not self._same_match() or leg_el.get_attribute('data-atid') != 'oppRow||' + key
                or leg_el.inner_text().splitlines()[-3:] != [event, label, price]):
            info.update(suspended=True, live_odds=None)
        else:
            info.update(selection_id=key.split('||', 1)[0], match_text=event,
                        selection_text=label, live_odds=Decimal(price))
        return info

    def _inspect_receipt_modal(self):
        receipts = [el for el in self._driver.query_all(','.join(self._selectors.ticket_receipt))
                    if el.is_visible()]
        if len(receipts) != 1:
            return None
        tid = _clean_ticket_id(receipts[0].get_attribute('data-ticket-id'))
        receipt = super()._inspect_receipt_modal() if tid else None
        return receipt if receipt and receipt['ticket_id'] == tid else None

    def _find_scoped_storno_button(self, ticket_row):
        if ticket_row.get_attribute('data-storno-activated') != 'true':
            return None, []
        return super()._find_scoped_storno_button(ticket_row)

    def submit_leg(self, prepared_leg, *, dry_run=True, **kwargs):
        if dry_run is not True:
            raise PilotLockError('Tipsport offline only')
        return super().submit_leg(prepared_leg, dry_run=True, **kwargs)

    def cancel_leg_online(self, ticket_id, *, dry_run=True, accepted_at=None, placed_at=None,
                          event_start_at=None, now_ts=None, **kwargs):
        if dry_run is not True:
            raise PilotLockError('Tipsport offline only')
        deadline = None
        if isinstance(ticket_id, CancelTicketRequest):
            req = ticket_id
            if req.bookmaker != self.BOOKMAKER:
                raise ValueError('Wrong bookmaker for Tipsport cancellation')
            for key, value in (('expected_refund_cents', req.expected_refund_cents),
                               ('accepted_at', req.accepted_at)):
                supplied = kwargs.get(key) if key != 'accepted_at' else accepted_at
                if supplied is not None and supplied != value:
                    raise ValueError(f'CancelTicketRequest disagrees with {key}')
            kwargs['expected_refund_cents'] = req.expected_refund_cents
            ticket_id, accepted_at = req.ticket_id, req.accepted_at
            if now_ts is None:
                now_ts = req.requested_at
            if req.event_start_at is not None:
                event_start_at = min(event_start_at, req.event_start_at) if event_start_at is not None else req.event_start_at
            deadline = req.ticket_storno_deadline_at
        if not isinstance(ticket_id, str) or not _clean_ticket_id(ticket_id):
            raise ValueError('Expected ticket ID or CancelTicketRequest')
        if accepted_at is not None and placed_at is not None and accepted_at != placed_at:
            raise ValueError('accepted_at and placed_at disagree')
        accepted = accepted_at if accepted_at is not None else placed_at
        now = self._now(now_ts)
        # Base treats min_window_seconds as a deadline. Enforce actual bounds here;
        # base still requires an active ticket control and checks the displayed countdown.
        reason = None
        if not math.isfinite(now) or (accepted is not None and (not math.isfinite(accepted) or now < accepted)):
            reason = 'invalid_timestamps'
        elif event_start_at is not None and not math.isfinite(event_start_at):
            reason = 'invalid_event_start'
        elif event_start_at is not None and now >= event_start_at:
            reason = 'event_already_started'
        elif deadline is not None and now >= deadline:
            reason = 'storno_window_expired'
        if reason:
            code = AnomalyCode.STORNO_WINDOW_EXPIRED if reason == 'storno_window_expired' else AnomalyCode.STORNO_FAILED
            seq = self._record_audit(audit=self._resolve_audit(kwargs.get('audit')), leg=kwargs.get('leg'),
                                     state='STORNO', action='error', ticket_id=ticket_id,
                                     outcome=reason, error_code=code.value)
            return StornoResult(StornoStatus.STORNO_FAILED, self.BOOKMAKER, ticket_id, True, False,
                                now, reason=reason, anomaly_code=code, audit_step_seq=seq)
        return super().cancel_leg_online(ticket_id, dry_run=True, now_ts=now, **kwargs)


_TIPSPORT_CLIENT_BALANCE_SELECTORS: tuple[str, ...] = (
    'span[class*="ClientMenu-styled__AccountState"]',
    'div[class*="ClientMenu-styled__MoneyRow"] span[class*="AccountState"]',
    'header [data-atid="account-balance"]',
)
_TIPSPORT_EUR_RE = re.compile(
    r"(?<![\-\u2212])(\d{1,3}(?:[\s\u00a0]\d{3})+|\d+)(?:([.,])(\d{1,2}))?\s*(?:€|EUR\b)(?!\s*b\.)",
    re.IGNORECASE,
)


def _extract_tipsport_balance_minor(driver) -> int | None:
    for sel in _TIPSPORT_CLIENT_BALANCE_SELECTORS:
        try:
            els = driver.query_all(sel)
        except Exception:
            continue
        for el in els[:4]:
            try:
                if not el.is_visible():
                    continue
                txt = " ".join((el.inner_text() or "").split())
            except Exception:
                continue
            m = _TIPSPORT_EUR_RE.search(txt)
            if not m or re.search(r"(?:^|:)\s*[\-\u2212]\s*$", txt[:m.start()]):
                continue
            raw_whole, dec_sep, frac = m.group(1), m.group(2), m.group(3) or "00"
            if dec_sep and dec_sep in raw_whole:
                continue
            whole = re.sub(r"[\s\u00a0.,]", "", raw_whole)
            if len(frac) == 1:
                frac += "0"
            cents = parse_eur_cents(f"{whole}.{frac} EUR")
            if cents is not None and cents >= 0:
                return cents
    return None


class TipsportDryRunAdapter(BaseBrowserExecutionAdapter):
    """Preparation-only CDP adapter for TipsportSK. Never dismiss overlays, submit, or cancel."""

    BOOKMAKER = R.bookmaker
    _event_pattern = _MATCH

    def __init__(self, driver, **kwargs):
        if not isinstance(driver, ActiveCdpPageDriver):
            raise TypeError('Expected managed CDP slot')
        super().__init__(driver, bookmaker=self.BOOKMAKER, selectors=TIPSPORT_ACTIVE_SELECTORS, **kwargs)
        self._event_id = self._pick = None

    def _on_event(self):
        current = self._event_pattern.fullmatch(self.driver.url)
        return bool(current and self._event_id is not None and current[1] == self._event_id)

    def _overlay_visible(self):
        return any(e.is_visible() for e in self.driver.query_all('#tp-cookie,#tp-promo'))

    def _read_logged_in_and_balance(self):
        if not self._on_event():
            return False, None, None, None
        logged_in, cents, _txt, sel = super()._read_logged_in_and_balance()
        if logged_in:
            if cents is None:
                cents = _extract_tipsport_balance_minor(self.driver)
            return True, cents, None, sel
        avatars = [e for e in self.driver.query_all('div[class*="ClientMenu-styled__Avatar"]') if e.is_visible()]
        deposits = [e for e in self.driver.query_all('a[href="/moj-ucet/vlozit-peniaze"]') if e.is_visible()]
        if avatars and deposits:
            return True, _extract_tipsport_balance_minor(self.driver), None, 'div[class*="ClientMenu-styled__Avatar"]'
        return False, None, None, None

    def clear_betslip(self, **kwargs):
        return self._is_betslip_clean_empty()[0]

    def prepare_leg(self, match_url, *args, fixture, **kwargs):
        match = self._event_pattern.fullmatch(match_url) if isinstance(match_url, str) else None
        if (not isinstance(fixture, str) or not re.fullmatch(r'[0-9]+', fixture)
                or not match or match[1] != fixture or self._event_id is not None):
            raise LiveExecutionForbiddenError('Unbound or repeated TipsportSK preparation')
        self._event_id = fixture
        self._pick = None
        kwargs['clear_betslip_if_non_empty'] = False
        kwargs.setdefault('allow_balance_below_stake', False)
        return super().prepare_leg(match_url, *args, **kwargs)

    def _find_selection_candidates(self, *, market, selection, selection_id=None, market_id=None, event_name=None):
        self._pick = None
        if (not self._on_event() or self._overlay_visible() or not event_name or not market or not selection
                or not all(isinstance(i, str) and re.fullmatch(r'[0-9]+', i) for i in (selection_id, market_id))
                or not self._is_betslip_clean_empty()[0]):
            return None, []
        css = f'[data-id="{selection_id}"][data-event-id="{market_id}"]'
        els = self.driver.query_all(css)
        if len(els) != 1:
            return css, []
        el = els[0]
        lines = (el.inner_text() or '').splitlines()
        if (not el.is_visible() or not el.is_enabled() or _is_unsafe_control(el)
                or len(lines) != 2 or lines[0] != selection
                or not _PRICE.fullmatch(lines[1]) or Decimal(lines[1]) <= 1):
            return css, []
        key = f'{selection_id}||{market_id}||{lines[1]}||{self._event_id}'
        if el.get_attribute('data-atid') != 'content||ODD||' + key:
            return css, []
        self._pick = (key, event_name, f'{market}: {selection}', lines[1])
        return css, els

    def _pick_matches_request(self, el, **kwargs):
        return bool(
            self._pick
            and super()._pick_matches_request(el, **kwargs)
            and self._on_event()
            and not self._overlay_visible()
            and self.check_session_health(record_audit=False).healthy
            and self._is_betslip_clean_empty()[0]
            and el.get_attribute('data-atid') == 'content||ODD||' + self._pick[0]
        )

    def _read_candidate_odds(self, el):
        if not self._pick or not self._on_event() or el.get_attribute('data-atid') != 'content||ODD||' + self._pick[0]:
            raise BrowserDriverError('TipsportSK selection changed')
        return Decimal(self._pick[3])

    def _locate_stake_input(self):
        selector, field, error = super()._locate_stake_input()
        if field and (not self._on_event() or field.get_attribute('readonly') is not None
                      or (field.get_attribute('type') or 'text').lower() not in ('text', 'number', 'tel')):
            return selector, None, 'unsafe_stake_input'
        return selector, field, error

    def _read_betslip_payout_cents(self):
        if not self._on_event() or self._betslip_root() is None:
            return None
        return super()._read_betslip_payout_cents()

    def _read_betslip_leg_info(self, leg_el):
        info = super()._read_betslip_leg_info(leg_el)
        if not self._pick:
            info.update(suspended=True, live_odds=None)
            return info
        key, event, label, price = self._pick
        if (not self._on_event() or leg_el.get_attribute('data-atid') != 'oppRow||' + key
                or (leg_el.inner_text() or '').splitlines()[-3:] != [event, label, price]):
            info.update(suspended=True, live_odds=None)
        else:
            info.update(selection_id=key.split('||', 1)[0], match_text=event,
                        selection_text=label, live_odds=parse_odds_decimal(price))
        return info

    def _verify_betslip_leg_matches(self, leg_info, *, selection, selection_id):
        if not self._pick or leg_info.get('suspended'):
            return False
        key, _event, label, _price = self._pick
        return (
            key.split('||', 1)[0] == selection_id
            and leg_info.get('selection_id') == selection_id
            and label.endswith(f': {selection}')
        )

    def submit_leg(self, *args, **kwargs):
        raise LiveExecutionForbiddenError('TipsportSK preparation only')

    def cancel_leg_online(self, *args, **kwargs):
        raise LiveExecutionForbiddenError('TipsportSK preparation only')
