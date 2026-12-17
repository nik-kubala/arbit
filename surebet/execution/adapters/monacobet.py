"""MonacoBet PREMATCH: provisional offline Playwright selectors, never live execution.

The portal URL identifies no event. Bind the native triple and the displayed
proposition in the one DualSoft frame, then verify both again on the slip.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..journal import LiveExecutionForbiddenError
from ..readers.models import parse_countdown_seconds, parse_eur_cents, parse_odds_decimal
from ..readers.selectors import MONACOBET_ALLOWED_FRAME_ORIGINS
from ..readers.waf import detect_access_gate
from ..state_machine import assert_offline_only
from ..storno import evaluate_storno_window
from .base import (
    ActiveSelectorMap, AnomalyCode, BaseBrowserExecutionAdapter, SessionHealthResult,
    SessionHealthStatus, StornoResult, StornoStatus, _clean_ticket_id, _is_unsafe_control,
    _resolve_expected_refund_cents,
)
from .driver import NavigationResponse, PlaywrightElement, PlaywrightPageDriver

_PORTAL = 'https://kurzy.monacobet.sk/kurzy'
_WRAPPER = 'https://kurzy.monacobet.sk/wrapper'
_OFFER = MONACOBET_ALLOWED_FRAME_ORIGINS[0] + '/offer/sk'
_BALANCE = '[data-ds-user-balance="1"], [data-dualsoft-role="user-balance"]'
_RECEIPT = '[data-dualsoft-role="ticket-receipt"]'
_STORNO = '[data-dualsoft-role="storno-section"]'
_DENY = '#cookie-veil > .cookie-box > button.uc-deny-button[type="button"]'
_SELECTORS = ActiveSelectorMap(
    bookmaker='MonacoBetSK',
    dom_source='tools/e2e/mock_bookmakers.py; execution/readers/fixtures/bookmaker_pages.py (offline)',
    balance_display=(_BALANCE,), logged_out_indicators=('[data-ds-guest="1"]',),
    guest_text_markers=('Prihlásiť sa', 'Prihlásiť'),
    betslip_wrapper=('[data-ds-betslip]',), betslip_leg=('[data-ds-betslip-item]',),
    betslip_empty_markers=('[data-ds-betslip] [data-ds-betslip-empty]',),
    require_empty_marker_before_pick=True, betslip_odds=('[data-ds-item-odds]',),
    betslip_stake_input=('input[type="text"][data-ds-stake-input]',),
    betslip_payout=('[data-ds-potential-payout]',),
    stake_cap_banner=('[data-dualsoft-role="stake-cap-banner"]',),
    submit_button=('button[type="button"][data-ds-betslip-submit]',),
    ticket_receipt=(_RECEIPT,),
    storno_button=(_STORNO + ' > button[type="button"][data-dualsoft-role="storno-button"]',),
    storno_countdown=(_STORNO + ' > [data-dualsoft-role="storno-countdown"]',),
)


def _dry_only(dry_run):
    assert_offline_only()
    if dry_run is not True:
        raise LiveExecutionForbiddenError('MonacoBetSK is offline dry-run only')


def _one_text(root, selector):
    items = root.query_all(selector)
    return items[0].inner_text().strip() if len(items) == 1 and items[0].is_visible() else None


def _price(el, attr='data-ds-odds'):
    raw = el.get_attribute(attr) or ''
    return parse_odds_decimal(raw) if re.fullmatch(r'[0-9]+\.[0-9]{2}', raw) else None


@dataclass(frozen=True)
class _Target:
    fixture: str
    event: str
    market_id: str
    market: str
    selection_id: str
    selection: str


class _FrameElement(PlaywrightElement):
    """Keep global audit coordinates; localize only the driver's DOM hit checks."""

    def __init__(self, locator, portal, frame):
        super().__init__(locator)
        self._portal = portal
        self._frame = frame

    def query_all(self, selector):
        return [_FrameElement(el._locator, self._portal, self._frame) for el in super().query_all(selector)]

    def _hit_result(self, cx, cy, *, timeout_ms=5000):
        point = self._portal.local_point(self._frame, (cx, cy))
        if point is None:
            return {'ok': False, 'reason': 'obstructed-frame'}
        return super()._hit_result(*point, timeout_ms=timeout_ms)


class _Portal(PlaywrightPageDriver):
    """Keep navigation/screenshots in the portal; scope DOM queries to the sportsbook."""
    def __init__(self, page):
        super().__init__(page)
        self.frames = ()
        self.blocked = None
        self.require_offline()
        page.on('response', self._response)

    def require_offline(self):
        _dry_only(True)
        if self.raw_page.evaluate('navigator.onLine') is not False:
            raise LiveExecutionForbiddenError('MonacoBetSK requires an offline browser context')

    def _response(self, response):
        if response.status >= 300:
            self.blocked = response.status

    def valid(self):
        return (bool(self.frames) and not self.blocked and self.raw_page.url == _PORTAL
                and len(self.raw_page.frames) == len(self.frames)
                and all(not f.is_detached() and f.url == url for f, url in self.frames))

    def goto(self, url, *, timeout_ms=20000):
        self.require_offline()
        self.frames = ()
        if url != _PORTAL or self.blocked:
            return NavigationResponse(url=_PORTAL, error_text='unexpected_portal_or_access_stop')
        response = super().goto(url, timeout_ms=timeout_ms)
        if response.status != 200 or response.error_text or self.url != _PORTAL:
            return response
        self.raw_page.wait_for_load_state('load', timeout=timeout_ms)
        # After reload Playwright can retain detached OOPIFs in parent.child_frames.
        active = self.raw_page.frames
        frame = self.raw_page.main_frame
        chain = [(frame, _PORTAL)]
        children = [f for f in active if f.parent_frame is frame]
        if len(children) == 1 and children[0].url == _WRAPPER:
            frame = children[0]
            chain.append((frame, _WRAPPER))
            children = [f for f in active if f.parent_frame is frame]
        if len(children) == 1 and children[0].url == _OFFER:
            self.frames = (*chain, (children[0], _OFFER))
        return response

    def readonly_page_view(self):
        return self.frames[-1][0] if self.valid() else self.raw_page

    def query_all(self, selector):
        if not self.valid():
            return []
        frame = self.frames[-1][0]
        return [_FrameElement(el._locator, self, frame) for el in PlaywrightPageDriver(frame).query_all(selector)]

    def local_point(self, frame, xy):
        if not self.valid():
            return None
        if frame is self.frames[0][0]:
            return xy
        x, y = xy
        for child, _ in self.frames[1:]:
            owner = child.frame_element()
            try:
                offset = owner.evaluate('''(node, [x, y]) => {
                    if (document.elementFromPoint(x, y) !== node) return null;
                    const rect = node.getBoundingClientRect();
                    return [rect.left + node.clientLeft, rect.top + node.clientTop];
                }''', [x, y])
            finally:
                owner.dispose()
            if not offset:
                return None
            x, y = x - offset[0], y - offset[1]
            if child is frame:
                return x, y
        return None

    def hit(self, frame, el, xy):
        point = self.local_point(frame, xy)
        return point is not None and el._locator.evaluate('''(target, [x, y]) =>
            target.contains(document.elementFromPoint(x, y))''', point)


class MonacoBetSKAdapter(BaseBrowserExecutionAdapter):
    BOOKMAKER = 'MonacoBetSK'

    def __init__(self, page, *, audit=None, action_timeout_s=5.0):
        self._portal = _Portal(page)
        super().__init__(self._portal, selectors=_SELECTORS, audit=audit, action_timeout_s=action_timeout_s)
        self._prepared = None
        self._refund = None

    def check_session_health(self, **kwargs):
        self._portal.require_offline()
        reason = None
        if not self._portal.valid():
            reason = f'http_{self._portal.blocked}' if self._portal.blocked else 'unexpected_frame_chain'
        else:
            for frame, _ in self._portal.frames[:-1]:
                gate = detect_access_gate(frame, self.bookmaker)
                if gate.blocked or gate.signals.has_login_input:
                    reason = gate.kind.value if gate.blocked else 'login_input'
                    break
                if frame.locator(','.join(self.selectors.two_fa_selectors)).count():
                    reason = 'two_factor_challenge'
                    break
        if not reason:
            return super().check_session_health(**kwargs)
        seq = None
        if kwargs.get('record_audit', True):
            seq = self._record_audit(audit=kwargs.get('audit'), leg=kwargs.get('leg'),
                                     state=kwargs.get('state', 'SESSION_CHECK'), action='check_login',
                                     outcome='needs_attention', error=reason)
        return SessionHealthResult(self.bookmaker, SessionHealthStatus.NEEDS_ATTENTION, False, False,
                                   needs_attention=True, attention_reason=reason, detail=reason,
                                   checked_at=self._now(kwargs.get('observed_at')), audit_step_seq=seq)

    def _read_logged_in_and_balance(self):
        portal = self._portal.raw_page.locator('[data-monaco-account="logged-in"]')
        if (portal.count() != 1 or not portal.is_visible() or len(self.driver.query_all(_BALANCE)) != 1
                or self.driver.query_all('[data-ds-otb]') or len(self.driver.query_all('[data-ds-betslip]')) != 1):
            return False, None, None, None
        logged_in, cents, text, selector = super()._read_logged_in_and_balance()
        if cents is None or parse_eur_cents(portal.inner_text()) != cents:
            return False, None, None, None
        return logged_in, cents, text, selector

    def _prepare_click_target(self, el):
        if el.get_attribute('data-ds-market-id') is not None and (
                _is_unsafe_control(el) or self._read_candidate_odds(el) is None):
            return None, 'invalid_pick'
        xy, error = super()._prepare_click_target(el)
        if error or not self._portal.valid():
            return None, error or 'invalid_frame'
        if not self._portal.hit(self._portal.frames[-1][0], el, xy):
            return None, 'obstructed_target'
        return xy, None

    def _dismiss_cookies(self):
        for frame, _ in self._portal.frames:
            if not frame.locator('#cookie-veil').count():
                continue
            button = frame.locator(_DENY)
            if button.count() != 1 or button.inner_text().strip() != 'Odmietnuť':
                return False
            el = _FrameElement(button, self._portal, frame)
            xy, error = super()._prepare_click_target(el)
            if error or _is_unsafe_control(el) or not self._portal.hit(frame, el, xy):
                return False
            el.click()
            gone = not frame.locator('#cookie-veil').count()
            self._record_audit(audit=self._prepare_audit, leg=self._leg, state='COOKIE_OVERLAY', action='open_match',
                               selector=_DENY, click_xy=xy, outcome='dismissed' if gone else 'still_visible',
                               meta={'frame': frame.url})
            if not gone or not self.check_session_health(record_audit=False).healthy:
                return False
        return True

    def prepare_leg(self, match_url, market, selection, stake_eur, min_acceptable_odds, *, fixture_id,
                    event_name, market_id, selection_id, audit=None, leg=None, **kwargs):
        self._prepared = None
        self._target = _Target(fixture_id, event_name, market_id, market, selection_id, selection)
        self._prepare_audit, self._leg = audit, leg
        result = super().prepare_leg(match_url, market, selection, stake_eur, min_acceptable_odds,
                                     event_name=event_name, market_id=market_id, selection_id=selection_id,
                                     audit=audit, leg=leg, **kwargs)
        if result.ready:
            self._prepared = result
        return result

    def _find_selection_candidates(self, **kwargs):
        t = self._target
        if (not all(isinstance(s, str) and s.strip() for s in (t.event, t.market, t.selection))
                or not all(isinstance(s, str) and re.fullmatch(r'[1-9][0-9]*', s) for s in (t.fixture, t.selection_id))
                or not isinstance(t.market_id, str) or not re.fullmatch(r'[0-9]+:[A-Za-z0-9=.+_-]+', t.market_id)):
            return None, []
        event = f'[data-ds-event-id="{t.fixture}"][data-ds-event-name]'
        selector = (event + f' > button[type="button"][data-ds-market-id="{t.market_id}"]'
                    f'[data-ds-selection-id="{t.selection_id}"]')
        events = self.driver.query_all(event)
        if (len(events) != 1 or events[0].get_attribute('data-ds-event-name') != t.event
                or _one_text(events[0], 'h2') != t.event):
            return selector, []
        candidates = self.driver.query_all(selector)
        if len(candidates) != 1:
            return selector, candidates
        el = candidates[0]
        if (_is_unsafe_control(el) or not el.is_enabled() or not el.is_visible()
                or self._read_candidate_odds(el) is None or not self._dismiss_cookies()):
            return selector, []
        # Never let a rerender after dismissing the overlay turn nth(0) into a different pick.
        frame = self._portal.frames[-1][0]
        exact = frame.locator(selector + '[data-ds-status="U"]:enabled')
        return selector, [_FrameElement(exact, self._portal, frame)] if exact.count() == 1 else []

    def _read_candidate_odds(self, el):
        t = self._target
        if (el.get_attribute('data-ds-status') == 'U' and el.inner_text().splitlines() ==
                [f'{t.market} · {t.selection}', el.get_attribute('data-ds-odds')]):
            return _price(el)
        return None

    def _read_betslip_leg_info(self, leg_el):
        t = self._target
        text = leg_el.inner_text()
        odds = _price(leg_el)
        shown = _one_text(leg_el, '[data-ds-item-odds]')
        valid = (odds is not None and leg_el.get_attribute('data-ds-event-id') == t.fixture
                 and leg_el.get_attribute('data-ds-market-id') == t.market_id
                 and leg_el.get_attribute('data-ds-selection-id') == t.selection_id
                 and leg_el.get_attribute('data-ds-status') in (None, 'U')
                 and leg_el.get_attribute('data-suspended') in (None, 'false')
                 and shown == leg_el.get_attribute('data-ds-odds')
                 and text.splitlines() == [t.event, f'{t.market} : {t.selection}', shown])
        return dict(live_odds=odds if valid else None, suspended=not valid, full_text=text,
                    selection_text=t.selection, selection_id=t.selection_id if valid else None)

    def _verify_betslip_leg_matches(self, leg_info, *, selection, selection_id):
        return (not leg_info['suspended'] and selection_id == leg_info['selection_id']
                and selection == self._target.selection)

    def _locate_stake_input(self):
        sel, field, error = super()._locate_stake_input()
        if field and field.get_attribute('readonly') is not None:
            return sel, None, 'readonly_stake'
        return sel, field, error

    def _locate_submit_button(self):
        root = self._betslip_root()
        if root is None:
            return None, None, 'missing_slip'
        legs = self._betslip_leg_elements()
        inputs = root.query_all(self.selectors.betslip_stake_input[0])
        odds = self._read_betslip_leg_info(legs[0])['live_odds'] if len(legs) == 1 else None
        stake = parse_eur_cents(inputs[0].input_value()) if len(inputs) == 1 else None
        payout = parse_eur_cents(_one_text(root, self.selectors.betslip_payout[0]))
        if not stake or not odds or payout != stake * odds:
            return None, None, 'unverified_payout'
        sel, button, error = super()._locate_submit_button()
        if button and button.inner_text().strip() != 'Podať tiket':
            return sel, None, 'unknown_submit'
        return sel, button, error

    def _require_prepared(self, prepared):
        if self._prepared is None or prepared != self._prepared:
            raise ValueError('not the currently prepared MonacoBet leg')

    def recheck_prepared_leg(self, prepared, **kwargs):
        self._require_prepared(prepared)
        result = super().recheck_prepared_leg(prepared, **kwargs)
        self._prepared = result if result.ready else None
        return result

    def submit_leg(self, prepared_leg, *, dry_run=True, **kwargs):
        _dry_only(dry_run)
        self._require_prepared(prepared_leg)
        return super().submit_leg(prepared_leg, dry_run=True, **kwargs)

    def _navigate_to_tickets_view(self, tickets_url):
        # No verified tickets URL: only inspect an already open receipt.
        return None, 'unsupported_tickets_url' if tickets_url else None

    def _find_exact_ticket_rows(self, ticket_id):
        rows = [r for r in self.driver.query_all(_RECEIPT) if r.get_attribute('data-ticket-id') == ticket_id]
        if len(rows) != 1:
            return _RECEIPT, []
        row = rows[0]
        cents = parse_eur_cents(_one_text(row, '[data-field="stake"]'))
        if (not row.is_visible() or _one_text(row, '[data-field="ticket-id"]') != ticket_id
                or row.get_attribute('data-status') != 'accepted' or _one_text(row, '[data-field="status"]') != 'Prijatý'
                or not cents or str(cents) != row.get_attribute('data-stake-cents')
                or not _price(row, 'data-odds') or _one_text(row, '[data-field="odds"]') != row.get_attribute('data-odds')):
            return _RECEIPT, []
        return _RECEIPT, rows

    def _find_scoped_storno_button(self, ticket_row):
        countdown = _one_text(ticket_row, self.selectors.storno_countdown[0]) or ''
        sel, buttons = super()._find_scoped_storno_button(ticket_row)
        if (not re.fullmatch(r'[0-9]{2}:[0-5][0-9]', countdown) or not parse_countdown_seconds(countdown)
                or str(self._refund) != ticket_row.get_attribute('data-stake-cents')
                or len(buttons) != 1 or buttons[0].inner_text().strip() != 'Stornovať tiket'):
            return sel, []
        return sel, buttons

    def query_ticket_status(self, ticket_id, **kwargs):
        if not isinstance(ticket_id, str) or _clean_ticket_id(ticket_id) != ticket_id:
            raise ValueError('exact ticket ID required')
        return super().query_ticket_status(ticket_id, **kwargs)

    def cancel_leg_online(self, ticket_id, *, accepted_at=None, event_start_at=None, is_live=False,
                          dry_run=True, now_ts=None, audit=None, leg=None, **kwargs):
        _dry_only(dry_run)
        if not isinstance(ticket_id, str) or _clean_ticket_id(ticket_id) != ticket_id:
            raise ValueError('exact ticket ID required')
        now = self._now(now_ts)
        window = evaluate_storno_window(self.bookmaker, accepted_at, now, event_start_at=event_start_at,
                                        is_live=is_live)
        # PERIX Dodatok 2, bod 21: conditional, potentially shortened by event start.
        if not window.eligible or not window.remaining_sec or event_start_at is None:
            reason = window.reason or 'no_safe_storno_window'
            seq = self._record_audit(audit=audit, leg=leg, state='STORNO', action='error',
                                     ticket_id=ticket_id, outcome='storno_unavailable', error=reason)
            return StornoResult(StornoStatus.STORNO_FAILED, self.bookmaker, ticket_id, True, False, now,
                                reason=reason, anomaly_code=AnomalyCode.STORNO_FAILED, audit_step_seq=seq)
        self._refund = _resolve_expected_refund_cents(
            expected_refund_cents=kwargs.get('expected_refund_cents'),
            expected_stake_cents=kwargs.get('expected_stake_cents'), expected_stake_eur=kwargs.get('expected_stake_eur'))
        return super().cancel_leg_online(ticket_id, accepted_at=accepted_at, event_start_at=event_start_at,
                                         dry_run=True, now_ts=now, audit=audit, leg=leg, **kwargs)
