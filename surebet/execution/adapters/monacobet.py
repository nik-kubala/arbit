"""MonacoBet PREMATCH: provisional offline Playwright selectors, never live execution.

The portal URL identifies no event. Bind the native triple and the displayed
proposition in the one DualSoft frame, then verify both again on the slip.
"""
from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from time import monotonic
from urllib.parse import parse_qs, parse_qsl, urlsplit

from ...session_balance import SESSION_DENIAL_SELECTORS, read_session_balance, resolve_session_balance
from ..journal import LiveExecutionForbiddenError
from ..readers.models import parse_countdown_seconds, parse_eur_cents, parse_odds_decimal
from ..readers.selectors import MONACOBET_ALLOWED_FRAME_ORIGINS, UNSAFE_ACTION_SELECTORS
from ..readers.waf import detect_access_gate
from ..state_machine import assert_offline_only
from ..storno import evaluate_storno_window
from .base import (
    ActiveSelectorMap, AnomalyCode, BaseBrowserExecutionAdapter, SessionHealthResult,
    SessionHealthStatus, StornoResult, StornoStatus, _clean_ticket_id, _is_unsafe_control,
    _CDP_STAKE_FIELD_SNAPSHOT_JS, _CONTROL_ATTRS, _GATE_GROUPS, _MemoReadOnlyDriver, _TWO_FA_TEXT_MARKERS, _norm_ci,
    _SESSION_BALANCE_ROWS_JS, _hit_proof_scope, _resolve_expected_refund_cents, _unsafe_control_values,
)
from .driver import (
    ActiveCdpElement, ActiveCdpPageDriver, BrowserDriverError, ElementClickInterceptedError,
    NavigationResponse, PlaywrightElement, PlaywrightPageDriver, ReadOnlyDriverPageView,
)
from .tipos import _IS_VIS_JS, _JS_UNSUPPORTED, _eval_page_js, _evaluate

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
        portal_cents, _, _ = read_session_balance(lambda _: [portal], ("portal",))
        if cents is None or portal_cents != cents:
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


_MONACOBET_ALLOWED_ORIGIN = MONACOBET_ALLOWED_FRAME_ORIGINS[0]
_MONACOBET_DETAIL_URL_TEMPLATE = _MONACOBET_ALLOWED_ORIGIN + '/sport-betting/highlights?specialWord=special&matchCode={fixture}'
_MONACOBET_PLAYER_TOGGLE = 'a.shf-button[data-test-role="menu__toggle menu__toggle--player"]'
_MONACOBET_USER_ICON = 'a.shf-button[data-test-role="menu__toggle menu__toggle--player"] .monacobet-icon--user'
_MONACOBET_LOGIN_TOGGLE = 'a[data-test-role="menu__toggle menu__toggle--login"]'
_MONACOBET_FIXTURE_ID = re.compile(r'[A-Za-z0-9_.:-]{1,128}')
_MONACOBET_NUMERIC_FIXTURE_ID = re.compile(r'[0-9]{1,20}')
_MONACOBET_LINE_RE = re.compile(r'[+-]?[0-9]+(?:[.,][0-9]+)?')
_MONACOBET_INLINE_LINE_RE = re.compile(r'^(.+?)\s+([+-][0-9]+(?:[.,][0-9]+)?|[+-]?[0-9]+[.,][0-9]+)$')
_MONACOBET_MARKET_CODE_RE = re.compile(r'^([0-9]+):(.*)$')
_MONACOBET_SUBMIT_LABEL_RE = re.compile(r'poda|vsad|stavi|submit|place|accept|prija|potvrd|confirm', re.I)
_MONACOBET_MAX_DOM_SNIPPET_BYTES = 8192
_MONACOBET_DETAIL_BTN_SELECTOR = 'ds-match-special ds-odd button.odd-btn'
_MONACOBET_HIGHLIGHTS_BTN_SELECTOR = 'ds-es-match-desk ds-odd button.odd-btn'
_MONACOBET_COMPACT_DOM_SELECTORS = ('ds-match-special-header', 'ds-ticket .ticket-wrapper')
_MONACOBET_1X2_MARKETS = frozenset({
    'výsledok zápasu', 'vysledok zapasu', '1x2', 'zápas', 'zapas', 'winner',
})
_MONACOBET_1X2_PREFIXES = ('552:', '556:', '562:', '563:', '558:')
_MONACOBET_DRAW_TOKENS = frozenset({'x', '0', 'remíza', 'remiza', 'draw'})


def _norm_monaco_label(raw: str | None) -> str:
    """Normalize DualSoft labels: strip NBSP/extra whitespace, lowercase, fold combining accents."""
    if not isinstance(raw, str):
        return ''
    cleaned = re.sub(r'\s+', ' ', raw.replace('\xa0', ' ')).strip().lower()
    decomposed = unicodedata.normalize('NFKD', cleaned)
    return ''.join(ch for ch in decomposed if not unicodedata.combining(ch))


def _label_set(*labels: str) -> frozenset[str]:
    return frozenset(_norm_monaco_label(lbl) for lbl in labels)


_MONACOBET_FAMILY_LABELS: dict[str, frozenset[str]] = {
    '1x2': _label_set('výsledok zápasu', '1x2', 'zápas', 'konečný výsledok'),
    'winner': _label_set('víťaz zápasu', 'winner', '12', 'kto vyhrá'),
    'winner_ot': _label_set(
        'výsledok zápasu (vrátane predĺženia)',
        'víťaz zápasu (vr. predĺženia)', 'víťaz zápasu vrátane predĺženia',
        'winner (incl. overtime)', 'winner incl. overtime',
    ),
    'h2h_any': _label_set('výsledok zápasu', '1x2', 'zápas', 'konečný výsledok', 'víťaz zápasu', 'winner', '12'),
    'dnb': _label_set('stávka bez remízy', 'stávky bez remízy', 'draw no bet', 'dnb'),
    'double_chance': _label_set('dvojitá šanca', 'double chance', 'dc'),
    'btts': _label_set('oba tímy dajú gól', 'obaja dajú gól', 'oba tímy skórujú', 'both teams to score', 'btts'),
    'total': _label_set(
        'počet gólov v zápase', 'počet gólov', 'total', 'total goals',
        'počet bodov v zápase', 'počet bodov', 'total points',
        'počet setov v zápase', 'počet setov', 'total sets',
        'počet gemov v zápase', 'počet gemov', 'total games',
    ),
    'total_goals': _label_set('počet gólov v zápase', 'počet gólov', 'total', 'total goals'),
    'total_points': _label_set('počet bodov v zápase', 'počet bodov', 'total points'),
    'basket_half': _label_set('1. polčas - počet bodov', 'počet bodov v 1. polčase', '1st half - total'),
    'total_sets': _label_set('počet setov v zápase', 'počet setov', 'total sets'),
    'total_games': _label_set('počet gemov v zápase', 'počet gemov', 'total games'),
    'total_ot': _label_set(
        'počet bodov v zápase (vr. predĺženia)', 'počet bodov vrátane predĺženia',
        'počet bodov v zápase (vrátane predĺženia)', 'počet bodov v zápase vrátane predĺženia',
        'celkový počet bodov s predĺžením', 'počet bodov s predĺžením',
        'total (incl. overtime)', 'total incl. overtime',
    ),
    'home_total': _label_set(
        'počet gólov domácich v zápase', 'počet gólov domácich',
        'počet bodov domácich v zápase', 'počet bodov domácich',
        'počet gemov domácich v zápase', 'počet gemov domácich',
        'home total', 'home total games',
    ),
    'home_total_ot': _label_set(
        'počet bodov domácich (vr. predĺženia)', 'počet bodov domácich vrátane predĺženia',
        'počet bodov domácich (vrátane predĺženia)', 'počet bodov domácich v zápase (vr. predĺženia)',
        'počet bodov domácich v zápase (vrátane predĺženia)', 'počet bodov domácich v zápase vrátane predĺženia',
        'home total (incl. overtime)', 'home total incl. overtime',
    ),
    'away_total': _label_set(
        'počet gólov hostí v zápase', 'počet gólov hostí',
        'počet bodov hostí v zápase', 'počet bodov hostí',
        'počet gemov hostí v zápase', 'počet gemov hostí',
        'away total', 'away total games',
    ),
    'away_total_ot': _label_set(
        'počet bodov hostí (vr. predĺženia)', 'počet bodov hostí vrátane predĺženia',
        'počet bodov hostí (vrátane predĺženia)', 'počet bodov hostí v zápase (vr. predĺženia)',
        'počet bodov hostí v zápase (vrátane predĺženia)', 'počet bodov hostí v zápase vrátane predĺženia',
        'away total (incl. overtime)', 'away total incl. overtime',
    ),
    'handicap': _label_set('handicap', 'ázijský handicap'),
    'game_handicap': _label_set('gem handicap', 'handicap gemov', 'handicap gemov v zápase', 'game handicap'),
    'set_handicap': _label_set('set handicap', 'handicap setov', 'handicap setov v zápase', 'set handicap'),
    'handicap_ot': _label_set(
        'handicap (vrátane predĺženia)',
        'handicap (vr. predĺženia)', 'handicap vrátane predĺženia',
        'handicap (incl. overtime)', 'handicap incl. overtime',
    ),
    'h1_1x2': _label_set(
        '1. polčas - výsledok', '1. polčas - 1x2', 'výsledok 1. polčasu', '1. polčas', '1st half - 1x2',
    ),
    'h2_1x2': _label_set(
        '2. polčas - výsledok', '2. polčas - 1x2', 'výsledok 2. polčasu', '2. polčas', '2nd half - 1x2',
    ),
    'h1_total': _label_set(
        '1. polčas - počet gólov', 'počet gólov v 1. polčase',
        '1. polčas - počet bodov', 'počet bodov v 1. polčase', '1st half - total',
    ),
    'h1_home_total': _label_set(
        '1. polčas - počet gólov domácich', 'počet gólov domácich v 1. polčase',
        '1. polčas - počet bodov domácich', 'počet bodov domácich v 1. polčase', '1st half - home total',
    ),
    'h1_away_total': _label_set(
        '1. polčas - počet gólov hostí', 'počet gólov hostí v 1. polčase',
        '1. polčas - počet bodov hostí', 'počet bodov hostí v 1. polčase', '1st half - away total',
    ),
    'h2_total': _label_set('2. polčas - počet gólov', 'počet gólov v 2. polčase', '2nd half - total'),
    'h2_home_total': _label_set(
        '2. polčas - počet gólov domácich', 'počet gólov domácich v 2. polčase', '2nd half - home total',
    ),
    'h2_away_total': _label_set(
        '2. polčas - počet gólov hostí', 'počet gólov hostí v 2. polčase', '2nd half - away total',
    ),
    'h1_dc': _label_set(
        '1. polčas - dvojitá šanca', 'dvojitá šanca v 1. polčase', 'dvojitá šanca 1. polčas', '1st half - double chance',
    ),
    'h2_dc': _label_set(
        '2. polčas - dvojitá šanca', 'dvojitá šanca v 2. polčase', 'dvojitá šanca 2. polčas', '2nd half - double chance',
    ),
    'h1_dnb': _label_set(
        '1. polčas - stávka bez remízy', 'stávka bez remízy v 1. polčase', 'stávka bez remízy 1. polčas',
        '1st half - draw no bet',
    ),
    'h2_dnb': _label_set(
        '2. polčas - stávka bez remízy', 'stávka bez remízy v 2. polčase', 'stávka bez remízy 2. polčas',
        '2nd half - draw no bet',
    ),
    'h1_btts': _label_set(
        '1. polčas - oba tímy dajú gól', 'oba tímy dajú gól v 1. polčase', 'oba tímy dajú gól 1. polčas',
        '1st half - both teams to score',
    ),
    'h2_btts': _label_set(
        '2. polčas - oba tímy dajú gól', 'oba tímy dajú gól v 2. polčase', 'oba tímy dajú gól 2. polčas',
        '2nd half - both teams to score',
    ),
    'q1_total': _label_set('1. štvrtina - počet bodov', '1st quarter - total'),
    'q2_total': _label_set('2. štvrtina - počet bodov', '2nd quarter - total'),
    'q3_total': _label_set('3. štvrtina - počet bodov', '3rd quarter - total'),
}

_MONACOBET_FAMILY_OUTCOME_KIND: dict[str, str] = {
    '1x2': '1x2', 'h1_1x2': '1x2', 'h2_1x2': '1x2',
    'winner': 'winner2', 'winner_ot': 'winner2',
    'h2h_any': 'h2h_any',
    'dnb': 'winner2', 'h1_dnb': 'winner2', 'h2_dnb': 'winner2',
    'double_chance': 'dc', 'h1_dc': 'dc', 'h2_dc': 'dc',
    'btts': 'btts', 'h1_btts': 'btts', 'h2_btts': 'btts',
    'total': 'ou', 'total_goals': 'ou', 'total_points': 'ou', 'total_sets': 'ou', 'total_games': 'ou',
    'basket_half': 'ou',
    'total_ot': 'ou', 'home_total': 'ou', 'home_total_ot': 'ou', 'away_total': 'ou', 'away_total_ot': 'ou',
    'h1_total': 'ou', 'h1_home_total': 'ou', 'h1_away_total': 'ou',
    'h2_total': 'ou', 'h2_home_total': 'ou', 'h2_away_total': 'ou',
    'q1_total': 'ou', 'q2_total': 'ou', 'q3_total': 'ou',
    'handicap': 'winner2', 'game_handicap': 'winner2', 'set_handicap': 'winner2', 'handicap_ot': 'winner2',
}

_MONACOBET_LINE_FAMILIES = frozenset({
    'total', 'total_goals', 'total_points', 'total_sets', 'total_games', 'total_ot', 'basket_half',
    'home_total', 'home_total_ot', 'away_total', 'away_total_ot',
    'handicap', 'game_handicap', 'set_handicap', 'handicap_ot',
    'h1_total', 'h1_home_total', 'h1_away_total',
    'h2_total', 'h2_home_total', 'h2_away_total',
    'q1_total', 'q2_total', 'q3_total',
})

_MONACOBET_TOTAL_FAMILIES = frozenset({
    'total', 'total_goals', 'total_points', 'total_sets', 'total_games', 'total_ot', 'basket_half',
    'home_total', 'home_total_ot', 'away_total', 'away_total_ot',
    'h1_total', 'h1_home_total', 'h1_away_total',
    'h2_total', 'h2_home_total', 'h2_away_total',
    'q1_total', 'q2_total', 'q3_total',
})

_MONACOBET_HANDICAP_FAMILIES = frozenset({'handicap', 'game_handicap', 'set_handicap', 'handicap_ot'})
_MONACOBET_QUARTER_TOTAL_FAMILIES = {'1': 'q1_total', '2': 'q2_total', '3': 'q3_total'}
_MONACOBET_INLINE_HC_RE = re.compile(r'^hc\s*([12])\s+([+-]?[0-9]+(?:[.,][0-9]+)?)$')
_MONACOBET_HC_SIDE_RE = re.compile(r'^hc\s*([12])$')

_MONACOBET_BETCODE_TO_FAMILY: dict[str, str] = {
    '552': '1x2', '556': '1x2', '558': '1x2', '562': '1x2', '563': '1x2',
    '1213': 'winner', '1211': 'winner', '984': 'winner', '140': 'winner_ot',
    '587': 'dnb', '592': 'dnb', '593': 'dnb',
    '581': 'double_chance', '585': 'double_chance', '586': 'double_chance',
    '636': 'btts', '638': 'btts',
    '610': 'total_goals', '614': 'total_goals', '615': 'total_goals',
    '383': 'total_points', '382': 'total_points',
    '495': 'total_sets', '988': 'total_games', '150': 'total_ot',
    '616': 'home_total', '619': 'home_total', '620': 'home_total', '989': 'home_total', '362': 'home_total_ot',
    '621': 'away_total', '624': 'away_total', '751': 'away_total', '990': 'away_total', '364': 'away_total_ot',
    '604': 'handicap', '985': 'game_handicap', '987': 'set_handicap', '146': 'handicap_ot',
    '681': 'h1_1x2', '684': 'h1_1x2', '686': 'h1_1x2',
    '287': 'h2_1x2',
    '260': 'h1_total', '263': 'basket_half',
    '265': 'h1_home_total', '268': 'h1_home_total',
    '270': 'h1_away_total', '273': 'h1_away_total',
    '301': 'h2_total', '304': 'h2_home_total', '305': 'h2_away_total',
    '692': 'h1_dc', '292': 'h2_dc',
    '695': 'h1_dnb', '294': 'h2_dnb',
    '279': 'h1_btts', '309': 'h2_btts',
}

# Verified DualSoft tipTypeCode (selection_id) -> canonical DualSoft tip token (from mapping.py).
_MONACOBET_SELECTION_ID_TO_TOKEN: dict[str, str] = {
    '1': '1', '2': 'X', '3': '2',
    '4': '1', '5': 'X', '6': '2',
    '235': '1', '236': 'X', '237': '2',
    '7': '1X', '8': '12', '9': 'X2',
    '397': '1X', '398': '12', '399': 'X2',
    '608': '1X', '609': '12', '610': 'X2',
    '264': '1', '265': '2',
    '611': '1', '612': '2',
    '613': '1', '614': '2',
    '272': 'Áno', '273': 'Nie',
    '291': 'Áno', '292': 'Nie',
    '299': 'Áno', '300': 'Nie',
    '227': 'Viac', '228': 'Menej',
    '229': 'Viac', '230': 'Menej',
    '355': 'Menej', '356': 'Viac',
    '357': 'Menej', '358': 'Viac',
    '371': 'Menej', '372': 'Viac',
    '373': 'Menej', '374': 'Viac',
    '390': 'Menej', '392': 'Viac',
    '393': 'Menej', '394': 'Viac',
    '395': 'Menej', '396': 'Viac',
    '50444': 'Menej', '50445': 'Viac',
    '50466': 'Menej', '50467': 'Viac',
    '50478': 'Menej', '50479': 'Viac',
    '50979': 'Viac', '50980': 'Menej',
    '50982': 'Menej', '50983': 'Viac',
    '50984': 'Menej', '50985': 'Viac',
    '50885': 'Menej', '50887': 'Viac',
    '256': 'Viac', '254': 'Menej',
    '50941': 'Viac', '50940': 'Menej',
    '50943': 'Viac', '50942': 'Menej',
    '51448': 'Viac', '51447': 'Menej',
    '53877': '1', '53878': '2',
    '50430': '1', '50431': '2',
    '251': '1', '253': '2',
    '50538': '1', '50539': '2',
    '50291': '1', '50293': '2',
    '201175': 'Viac', '201176': 'Menej',
}

_MONACOBET_GENERIC_TOTAL_SUB = frozenset({'total_goals', 'total_points', 'total_sets', 'total_games'})
_MONACOBET_HANDICAP_SUB = frozenset({'game_handicap', 'set_handicap'})
_POINTS_IDS = {'150': ('50444', '50445'), '263': ('50979', '50980')}
_MONACOBET_CANONICAL_SUFFIX_RE = re.compile(
    r'^((?:away|home)_(?:pts_)?totals?|totals?|ou|ah|hcp|handicap)_([+-]?[0-9]+(?:[.,][0-9]+)?)$'
)


@dataclass(frozen=True)
class _MonacoMarketSpec:
    family: str
    group_labels: frozenset[str]
    line: Decimal | None
    outcome_kind: str
    bet_code: str | None = None


def _parse_strict_line(raw: str | None) -> Decimal | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.replace('\xa0', ' ').strip()
    if not _MONACOBET_LINE_RE.fullmatch(cleaned):
        return None
    try:
        val = Decimal(cleaned.replace(',', '.'))
    except InvalidOperation:
        return None
    return val if val.is_finite() else None


def _parse_monaco_market_id(market_id: str | None) -> tuple[str | None, Decimal | None, bool]:
    """Parse ``<betCode>:<sv>`` into ``(bet_code, line, ok)``."""
    bc, line, _specifiers, ok = _parse_monaco_market_id_parts(market_id)
    return bc, line, ok


def _parse_monaco_market_id_parts(
    market_id: str | None,
) -> tuple[str | None, Decimal | None, dict[str, str], bool]:
    """Parse ``<betCode>:<sv>`` into ``(bet_code, line, specifiers, ok)``."""
    if market_id is None:
        return None, None, {}, True
    mid = str(market_id).strip()
    if not mid:
        return None, None, {}, True
    m = _MONACOBET_MARKET_CODE_RE.fullmatch(mid)
    if not m:
        return None, None, {}, False
    bc, sv = m.group(1), m.group(2).strip()
    if not sv or sv == 'NULL':
        return bc, None, {}, True
    seen: dict[str, str] = {}
    for item in sv.split(','):
        k, sep, v = item.partition('=')
        if not sep or not k or not v or k in seen:
            return bc, None, {}, False
        seen[k] = v
    has_total = 'total' in seen
    has_hcp = 'hcp' in seen
    if has_total and has_hcp:
        return bc, None, seen, False
    if has_total:
        line = _parse_strict_line(seen['total'])
        return bc, line, seen, line is not None
    if has_hcp:
        line = _parse_strict_line(seen['hcp'])
        return bc, line, seen, line is not None
    return bc, None, seen, True


def _parse_inline_handicap_label(raw: str | None) -> tuple[str, Decimal] | None:
    """Parse DualSoft inline handicap button label (``HC 1 -9.5`` / ``HC 2 +9.5``) into ``(side, signed_line)``."""
    norm = _norm_monaco_label(raw)
    m = _MONACOBET_INLINE_HC_RE.fullmatch(norm)
    if not m:
        return None
    line = _parse_strict_line(m.group(2))
    return (m.group(1), line) if line is not None else None


def _expected_handicap_side_line(spec_line: Decimal, expected_tip: str) -> Decimal | None:
    if expected_tip == '1':
        return spec_line
    if expected_tip == '2':
        return -spec_line
    return None


def _resolve_market_text_family(market: str) -> tuple[str | None, Decimal | None]:
    norm = _norm_monaco_label(market)
    if not norm:
        return None, None
    m_suf = _MONACOBET_CANONICAL_SUFFIX_RE.fullmatch(norm)
    if m_suf:
        prefix, raw_line = m_suf.group(1), m_suf.group(2)
        line = _parse_strict_line(raw_line)
        if line is None:
            return None, None
        if '_pts_' in prefix:
            return prefix.split('_', 1)[0] + '_total_ot', line
        if prefix.startswith('away_'):
            return 'away_total', line
        if prefix.startswith('home_'):
            return 'home_total', line
        if prefix in ('total', 'totals', 'ou'):
            return 'total', line
        return 'handicap', line
    if norm == 'h2h':
        return 'h2h_any', None
    if norm in ('draw_no_bet', 'dnb'):
        return 'dnb', None
    if norm in ('double_chance', 'dc'):
        return 'double_chance', None
    if norm in ('both_teams_to_score', 'btts'):
        return 'btts', None
    if norm in ('away_total', 'away_totals'):
        return 'away_total', None
    if norm in ('home_total', 'home_totals'):
        return 'home_total', None
    if norm in ('total', 'totals'):
        return 'total', None
    if norm in ('ah', 'hcp', 'handicap'):
        return 'handicap', None
    for fam, labels in _MONACOBET_FAMILY_LABELS.items():
        if fam in ('h2h_any', 'basket_half'):
            continue
        if norm in labels:
            return fam, None
    return None, None


def _families_compatible(mkt_fam: str | None, bc_fam: str | None) -> str | None:
    if mkt_fam is None and bc_fam is None:
        return None
    if mkt_fam is None:
        return bc_fam
    if bc_fam is None:
        return mkt_fam
    if mkt_fam == bc_fam:
        return bc_fam
    if mkt_fam == 'h2h_any' and bc_fam in ('1x2', 'winner', 'winner_ot'):
        return bc_fam
    if mkt_fam == 'winner' and bc_fam in ('1x2', 'winner_ot'):
        return bc_fam
    if mkt_fam == 'total' and (bc_fam in _MONACOBET_GENERIC_TOTAL_SUB or bc_fam == 'total_ot'):
        return bc_fam
    if mkt_fam == 'handicap' and (bc_fam in _MONACOBET_HANDICAP_SUB or bc_fam == 'handicap_ot'):
        return bc_fam
    return None


def _resolve_monaco_market_spec(market: str | None, market_id: str | None) -> _MonacoMarketSpec | None:
    if not isinstance(market, str) or not market.strip():
        return None
    bc, sv_line, sv_map, mid_ok = _parse_monaco_market_id_parts(market_id)
    if not mid_ok:
        return None
    bc_fam = _MONACOBET_BETCODE_TO_FAMILY.get(bc) if bc is not None else None
    mkt_fam, mkt_line = _resolve_market_text_family(market)
    norm = _norm_monaco_label(market)
    # Quarter totals (bc 378): strictly isolate Q1-Q3 (never Q4 due to OT ambiguity).
    if bc == '378' or norm == '{!quarternr} quarter - total' or re.fullmatch(r'q[1-9]_pts_totals_.*', norm):
        if bc != '378' or set(sv_map) != {'quarternr', 'total'} or sv_line is None or sv_line <= 0:
            return None
        qnr = sv_map.get('quarternr')
        q_fam = _MONACOBET_QUARTER_TOTAL_FAMILIES.get(qnr or '')
        if q_fam is None:
            return None
        q_can = re.fullmatch(r'q([1-3])_pts_totals_([0-9]+(?:[.,][0-9]+)?)', norm)
        if q_can:
            if q_can.group(1) != qnr or _parse_strict_line(q_can.group(2)) != sv_line:
                return None
        elif norm != '{!quarternr} quarter - total' and norm not in _MONACOBET_FAMILY_LABELS[q_fam]:
            return None
        return _MonacoMarketSpec(
            family=q_fam,
            group_labels=_MONACOBET_FAMILY_LABELS[q_fam],
            line=sv_line,
            outcome_kind='ou',
            bet_code=bc,
        )
    # Basketball OT handicap (bc 146): strictly require hcp-only sv and accept native or canonical pts_ah_<line>.
    if bc == '146' or norm.startswith('pts_ah_'):
        if bc != '146' or set(sv_map) != {'hcp'} or sv_line is None:
            return None
        pts_ah = re.fullmatch(r'pts_ah_([+-]?[0-9]+(?:[.,][0-9]+)?)', norm)
        if pts_ah:
            if _parse_strict_line(pts_ah.group(1)) != sv_line:
                return None
            mkt_fam, mkt_line = 'handicap_ot', sv_line
        elif mkt_fam is None:
            return None
    # Pilot prefers the native caption. Only its canonical fallback carries a line in the name.
    if bc in _POINTS_IDS:
        if sv_line is None or not re.fullmatch(r'[0-9]+:total=[0-9]+(?:\.[0-9]+)?', str(market_id)):
            return None
        points = re.fullmatch(r'(1h_)?pts_totals_([0-9]+(?:[.,][0-9]+)?)', norm)
        if points:
            if bool(points[1]) != (bc == '263') or _parse_strict_line(points[2]) != sv_line:
                return None
        elif norm not in _MONACOBET_FAMILY_LABELS[bc_fam]:
            return None
        mkt_fam = bc_fam
    elif (norm in _MONACOBET_FAMILY_LABELS['total_ot'] or norm.startswith('1h_pts_totals_')
          or (norm.startswith('pts_totals_') and bc_fam != 'total_points')
          or (norm == 'total' and bc_fam is None)):
        return None
    # A generic betCode fallback must not override a conflicting team, period or line.
    if mkt_fam in ('home_total_ot', 'away_total_ot') or bc_fam in ('home_total_ot', 'away_total_ot'):
        if (mkt_fam != bc_fam or sv_line is None
                or not re.fullmatch(r'(?:362|364):total=[0-9]+(?:\.[0-9]+)?', str(market_id))):
            return None
    if bc == '140' and sv_map:
        return None
    family = _families_compatible(mkt_fam, bc_fam)
    if family is None:
        return None
    if sv_line is not None and mkt_line is not None and sv_line != mkt_line:
        return None
    line = sv_line if sv_line is not None else mkt_line
    if family in _MONACOBET_HANDICAP_FAMILIES and bc is not None and set(sv_map) != {'hcp'}:
        return None
    if family in _MONACOBET_LINE_FAMILIES:
        if line is None:
            return None
        if family in _MONACOBET_TOTAL_FAMILIES and line <= 0:
            return None
    elif line is not None:
        return None
    return _MonacoMarketSpec(
        family=family,
        group_labels=_MONACOBET_FAMILY_LABELS[family],
        line=line,
        outcome_kind=_MONACOBET_FAMILY_OUTCOME_KIND[family],
        bet_code=bc,
    )


def _selection_text_to_token(selection: str, outcome_kind: str, home: str, away: str) -> str | None:
    norm = _norm_monaco_label(selection)
    if not norm:
        return None
    norm_home = _norm_monaco_label(home)
    norm_away = _norm_monaco_label(away)
    if outcome_kind == 'ou':
        has_under = any(k in norm for k in ('menej', 'nizsi', 'mensi')) or norm in ('under', 'u') or norm.startswith('under ')
        has_over = any(k in norm for k in ('viac', 'vyssi', 'vacsi')) or norm in ('over', 'o') or norm.startswith('over ')
        if has_under and not has_over:
            return 'Menej'
        if has_over and not has_under:
            return 'Viac'
        return None
    if outcome_kind == 'btts':
        if norm in ('ano', 'yes', 'gg', 'ggg'):
            return 'Áno'
        if norm in ('nie', 'no', 'ng', 'gng'):
            return 'Nie'
        return None
    if outcome_kind == 'dc':
        if norm in ('1x', '12', 'x2'):
            return norm.upper()
        return None
    if norm in ('1', 'home', 'domaci') or (norm_home and norm == norm_home):
        return '1'
    if norm in ('2', 'away', 'hostia', 'host') or (norm_away and norm == norm_away):
        return '2'
    if outcome_kind in ('1x2', 'h2h_any') and norm in ('x', '0', 'remiza', 'draw'):
        return 'X'
    return None


def _resolve_monaco_outcome(
    selection: str,
    selection_id: str | None,
    spec: _MonacoMarketSpec,
    home: str,
    away: str,
) -> str | None:
    sid = str(selection_id or '').strip()
    sid_tok = _MONACOBET_SELECTION_ID_TO_TOKEN.get(sid)
    txt_tok = _selection_text_to_token(selection, spec.outcome_kind, home, away)
    if spec.bet_code in _POINTS_IDS:
        if sid not in _POINTS_IDS[spec.bet_code] or txt_tok != sid_tok:
            return None
        text = _norm_monaco_label(selection)
        if re.search(r'\b(?:domac\w*|host\w*|home|away|stvrtin\w*|quarter|bez predlzenia|excluding overtime|regulation)\b', text):
            return None
        if spec.bet_code != '150' and re.search(r'\b(?:predlzen\w*|overtime|ot)\b', text):
            return None
        if spec.bet_code == '263':
            text = re.sub(r'\b(?:1\.\s*polcas\w*|prv\w* polcas\w*|1st half)\b', '', text)
        if re.search(r'\b(?:polcas\w*|half)\b', text):
            return None
        numbers = _MONACOBET_LINE_RE.findall(text)
        if numbers and (len(numbers) != 1 or _parse_strict_line(numbers[0]) != spec.line):
            return None
    if spec.family in ('home_total_ot', 'away_total_ot'):
        valid_ids = ('50466', '50467') if spec.family == 'home_total_ot' else ('50478', '50479')
        if sid not in valid_ids or txt_tok != sid_tok:
            return None
        text = _norm_monaco_label(selection)
        if re.search(r'\b(?:polcas\w*|stvrtin\w*|half|quarter|bez predlzenia|excluding overtime|regulation)\b', text):
            return None
        numbers = _MONACOBET_LINE_RE.findall(text)
        if numbers and (len(numbers) != 1 or _parse_strict_line(numbers[0]) != spec.line):
            return None
        if spec.family == 'home_total_ot' and re.search(r'\b(?:host\w*|away)\b', text):
            return None
        if spec.family == 'away_total_ot' and re.search(r'\b(?:domac\w*|home)\b', text):
            return None
    if spec.bet_code == '140':
        if sid not in ('50291', '50293'):
            return None
    if spec.bet_code == '146':
        if sid not in ('50430', '50431'):
            return None
        text = _norm_monaco_label(selection)
        if re.search(r'\b(?:polcas\w*|stvrtin\w*|half|quarter|bez predlzenia|excluding overtime|regulation)\b', text):
            return None
        hc_inline = _parse_inline_handicap_label(selection)
        if hc_inline is not None:
            if hc_inline[0] != sid_tok or hc_inline[1] != _expected_handicap_side_line(spec.line, sid_tok):
                return None
        else:
            has_home = bool(re.search(r'\b(?:domac\w*|home|hc\s*1)\b', text))
            has_away = bool(re.search(r'\b(?:host\w*|away|hc\s*2)\b', text))
            if (sid_tok == '1' and has_away and not has_home) or (sid_tok == '2' and has_home and not has_away):
                return None
    if spec.bet_code == '378':
        if sid not in ('201175', '201176'):
            return None
        text = _norm_monaco_label(selection)
        if re.search(r'\b(?:domac\w*|host\w*|home|away|polcas\w*|half|predlzen\w*|overtime|ot)\b', text):
            return None
        if 'total_+' in text and 'total_-' not in text:
            txt_tok = 'Viac'
        elif 'total_-' in text and 'total_+' not in text:
            txt_tok = 'Menej'
        if txt_tok != sid_tok:
            return None
        q_num = spec.family[1]
        for other_q in ('1', '2', '3', '4'):
            if other_q != q_num and re.search(rf'\b(?:q{other_q}|{other_q}\.\s*stvrtin\w*|{other_q}(?:st|nd|rd|th)\s+quarter)\b', text):
                return None
        cleaned = re.sub(rf'\b{q_num}\.\s*stvrtin\w*', '', text)
        numbers = _MONACOBET_LINE_RE.findall(cleaned)
        if numbers and (len(numbers) != 1 or _parse_strict_line(numbers[0]) != spec.line):
            return None
    if sid_tok is not None and txt_tok is not None and _norm_monaco_label(sid_tok) != _norm_monaco_label(txt_tok):
        return None
    token = sid_tok if sid_tok is not None else txt_tok
    if token is None:
        return None
    allowed_by_kind = {
        '1x2': {'1', 'X', '2'},
        'h2h_any': {'1', 'X', '2'},
        'winner2': {'1', '2'},
        'dc': {'1X', '12', 'X2'},
        'btts': {'Áno', 'Nie'},
        'ou': {'Menej', 'Viac'},
    }
    return token if token in allowed_by_kind[spec.outcome_kind] else None


def _tip_token_matches_expected(
    tip_token: str | None,
    expected_tip: str,
    outcome_kind: str,
    home: str,
    away: str,
) -> bool:
    if not tip_token:
        return False
    norm_tip = _norm_monaco_label(tip_token)
    if norm_tip == _norm_monaco_label(expected_tip):
        return True
    if outcome_kind == 'ou':
        if expected_tip == 'Viac':
            return norm_tip in ('viac', 'over', 'o')
        if expected_tip == 'Menej':
            return norm_tip in ('menej', 'under', 'u')
        return False
    if outcome_kind == 'btts':
        if expected_tip == 'Áno':
            return norm_tip in ('ano', 'yes', 'gg')
        if expected_tip == 'Nie':
            return norm_tip in ('nie', 'no', 'ng')
        return False
    if outcome_kind in ('1x2', 'h2h_any', 'winner2'):
        if expected_tip == '1':
            return norm_tip in ('1', 'home', 'domaci', _norm_monaco_label(home))
        if expected_tip == '2':
            return norm_tip in ('2', 'away', 'hostia', 'host', _norm_monaco_label(away))
        if expected_tip == 'X' and outcome_kind != 'winner2':
            return norm_tip in ('x', '0', 'remiza', 'draw')
    return False


def _is_monaco_unsafe_control(el) -> bool:
    if _is_unsafe_control(el):
        return True
    role = (el.get_attribute('data-dualsoft-role') or '').strip().lower()
    if role in ('betslip-submit', 'submit', 'storno-button'):
        return True
    cls_tokens = set((el.get_attribute('class') or '').split())
    return bool(cls_tokens & {'ticket-payin-btn', 'ticket-express-btn'})


def _oopif_has_match_code(url: str | None, fixture: str) -> bool:
    if not isinstance(url, str) or not _is_dualsoft_origin_url(url):
        return False
    parsed = urlsplit(url)
    return parse_qs(parsed.query, keep_blank_values=True).get('matchCode') == [fixture]


def _extract_odd_btn_label(btn, odd_val) -> str | None:
    return _odd_label(btn.inner_text(), odd_val)


def _odd_label(text, odd_val):
    if odd_val is None:
        return None
    raw = (text or '').replace('\xa0', ' ').strip()
    if not raw:
        return None
    parts = raw.split()
    if len(parts) < 2 or parse_odds_decimal(parts[-1]) != odd_val:
        return None
    label = ' '.join(parts[:-1]).strip()
    return label or None


def _visible_special_value_cols(odd_row) -> list:
    """Return visible line-value elements for ``odd_row``.

    Live DualSoft ``<ds-special-value-column>`` Angular hosts use
    ``display: contents`` (0x0 rect in Chromium CDP so ``host.is_visible()``
    is ``False``), while their inner ``.special-odd-btn`` / ``.odd-col``
    descendant has a real visible layout box.
    """
    out = []
    for sv in odd_row.query_all('ds-special-value-column'):
        inner = [el for el in sv.query_all('.special-odd-btn') if el.is_visible()]
        if not inner:
            inner = [el for el in sv.query_all('.odd-col') if el.is_visible()]
        if inner:
            out.append(inner[0])
        elif sv.is_visible():
            out.append(sv)
    return out


# Indexes are only hints. Re-read the bound native header, line and button before acting.
_DETAIL_SCAN_JS = r'''(button, [labels, attrs, collectDiag]) => {
  ''' + _IS_VIS_JS + r'''
  const visible = (root, sel) => Array.from(root.querySelectorAll(sel)).filter(isVis);
  const groups = document.querySelectorAll('ds-match-special ds-bet-group');
  let found = null;
  for (let i = 0; i < groups.length; ++i) {
    const allHeaders = Array.from(groups[i].querySelectorAll('.match-special-bet-pick-group'));
    const visHeaders = [];
    allHeaders.forEach((h, hIdx) => { if (isVis(h)) visHeaders.push([h, hIdx]); });
    if (!visHeaders.length) continue;
    const allRows = Array.from(groups[i].querySelectorAll('.odds-row'));
    for (const [header, hIdx] of visHeaders) {
      const names = visible(header, '.match-special-bet-pick-group--label');
      if (names.length !== 1) continue;
      const rawName = names[0].innerText.trim().replace(/\s+/g, ' ');
      const name = rawName.toLowerCase().normalize('NFKD').replace(/\p{M}/gu, '');
      if (!labels.includes(name)) continue;
      if (found) return null;
      let scopedRows;
      if (allHeaders.length === 1) {
        scopedRows = allRows.map((row, idx) => [row, idx]);
      } else {
        const owned = new Set();
        let sib = header.nextElementSibling;
        while (sib && !sib.matches('.match-special-bet-pick-group')
               && !sib.querySelector('.match-special-bet-pick-group')) {
          if (sib.matches('.odds-row')) owned.add(sib);
          for (const r of sib.querySelectorAll('.odds-row')) owned.add(r);
          sib = sib.nextElementSibling;
        }
        scopedRows = [];
        allRows.forEach((row, idx) => { if (owned.has(row)) scopedRows.push([row, idx]); });
      }
      const rows = [];
      for (const [row, idx] of scopedRows) {
        if (!isVis(row)) continue;
        const lines = [];
        for (const host of row.querySelectorAll('ds-special-value-column')) {
          let cols = visible(host, '.special-odd-btn');
          if (!cols.length) cols = visible(host, '.odd-col');
          if (!cols.length && isVis(host)) cols = [host];
          for (const col of cols) lines.push(col.innerText);
        }
        const choices = [];
        row.querySelectorAll('ds-odd button.odd-btn').forEach((b, pos) => {
          if (!isVis(b)) return;
          const prices = visible(b, 'span.odd-btn--odd');
          choices.push([pos, !button || b === button, b.innerText, prices.length === 1 ? prices[0].innerText : '',
                        Object.fromEntries(attrs.map(k => [k, b.getAttribute(k)]))]);
        });
        rows.push([idx, lines, choices]);
      }
      found = collectDiag ? [i, hIdx, rows, groups.length] : [i, hIdx, rows];
    }
  }
  if (found) return found;
  return collectDiag ? {miss: 'group', groupCount: groups.length} : false;
}'''


_CHOICE_ATTRS = _CONTROL_ATTRS + (
    'disabled', 'aria-disabled', 'data-dualsoft-role', 'class', 'data-suspended',
    'data-event-id', 'data-market-id', 'data-selection-id',
)


def _inline_handicap_row_matches(choices, spec_line: Decimal) -> bool:
    """Verify a DualSoft svPos='I' handicap row (``HC 1 {+hcp}`` / ``HC 2 {-hcp}``) matches exact ``spec_line``."""
    if len(choices) != 2:
        return False
    sides = set()
    for _pos, _bound, text, raw_price, _attrs in choices:
        price = parse_odds_decimal(raw_price)
        if price is None:
            return False
        hc = _parse_inline_handicap_label(_odd_label(text, price))
        if hc is None:
            return False
        side, hc_line = hc
        if hc_line != _expected_handicap_side_line(spec_line, side):
            return False
        sides.add(side)
    return sides == {'1', '2'}


def _choice_label_matches_expected(
    label: str | None,
    tip: str,
    spec: _MonacoMarketSpec,
    home: str,
    away: str,
    *,
    has_col_line: bool,
) -> bool:
    if spec.family in _MONACOBET_HANDICAP_FAMILIES and spec.line is not None:
        hc = _parse_inline_handicap_label(label)
        if hc is not None:
            return hc == (tip, _expected_handicap_side_line(spec.line, tip))
        if not has_col_line:
            return False
    return _tip_token_matches_expected(label, tip, spec.outcome_kind, home, away)


def _detail_scan(frame, spec, button=None, *, diag: dict | None = None):
    collect = diag is not None and button is None
    labels = [list(spec.group_labels), _CHOICE_ATTRS, collect]
    if button is None:
        data = _eval_page_js(frame, 'labels => (' + _DETAIL_SCAN_JS + ')(null, labels)', labels)
    else:
        data = _evaluate(button, _DETAIL_SCAN_JS, labels)
    if data is _JS_UNSUPPORTED or data is None or data is False:
        return data
    if isinstance(data, dict) and data.get('miss') == 'group':
        if diag is not None:
            diag['detail_miss_stage'] = 'group_missing'
            diag['detail_group_count'] = int(data.get('groupCount') or 0)
        return False
    group_idx, hdr_idx, rows = data[0], data[1], data[2]
    is_hcp = spec.family in _MONACOBET_HANDICAP_FAMILIES
    matching = []
    for idx, lines, choices in rows:
        if spec.line is None:
            if not lines:
                matching.append((idx, False, choices))
        elif len(lines) == 1:
            if _parse_strict_line(lines[0]) == spec.line:
                matching.append((idx, True, choices))
        elif not lines and is_hcp and _inline_handicap_row_matches(choices, spec.line):
            matching.append((idx, False, choices))
    if spec.line is not None and len(matching) > 1:
        return None
    if rows and not matching:
        if diag is not None:
            diag['detail_miss_stage'] = 'line_missing'
            diag['detail_group_count'] = int(data[3]) if len(data) > 3 else 0
        return False
    return group_idx, hdr_idx, matching


def _unsafe_choice(attrs, text):
    return (attrs['disabled'] is not None
            or (attrs['aria-disabled'] or '').strip().lower() == 'true'
            or (attrs['data-suspended'] or '').strip().lower() == 'true'
            or _unsafe_control_values(attrs, text)
            or (attrs['data-dualsoft-role'] or '').strip().lower() in ('betslip-submit', 'submit', 'storno-button')
            or bool({'ticket-payin-btn', 'ticket-express-btn'}.intersection((attrs['class'] or '').split())))


def _unique_choice(scan, tip, spec, home, away, *, request_ids=None):
    match = None
    for row, has_col_line, choices in scan[2]:
        for pos, bound, text, raw_price, attrs in choices:
            label = _odd_label(text, parse_odds_decimal(raw_price))
            if not _choice_label_matches_expected(label, tip, spec, home, away, has_col_line=has_col_line):
                continue
            if not bound or match is not None or _unsafe_choice(attrs, text):
                return None
            if request_ids and any(wanted and attrs[key] not in (None, wanted)
                                   for key, wanted in request_ids.items()):
                return None
            match = row, pos
    return match


def _wait_for_dom(frame, expression, arg, timeout_ms):
    """Bounded renderer-side wait. The result is a wakeup, never permission to act."""
    result = frame._send('Runtime.evaluate', {
        'awaitPromise': True, 'returnByValue': True,
        'expression': '''new Promise(resolve => {
          const ready = (''' + expression + ''');
          const arg = ''' + json.dumps(arg) + ''';
          if (ready(arg)) return resolve(true);
          const observer = new MutationObserver(check);
          function finish(ok) { observer.disconnect(); clearTimeout(timer); resolve(ok); }
          function check() { if (ready(arg)) finish(true); }
          const timer = setTimeout(() => finish(false), ''' + str(timeout_ms) + ''');
          observer.observe(document, {subtree:true, childList:true, attributes:true, characterData:true});
        })''',
    }, timeout=timeout_ms / 1000 + 1)
    if result.get('exceptionDetails') or not isinstance(result.get('result', {}).get('value'), bool):
        raise BrowserDriverError('Detail readiness check failed')
    return result['result']['value']


def _wait_for_group(frame, spec, remaining, *, expanded):
    # Number equivalence is only a wakeup hint. The subsequent scan requires the exact Decimal.
    is_hcp = spec.family in _MONACOBET_HANDICAP_FAMILIES
    return _wait_for_dom(frame, '''([labels, line, expanded, isHcp]) => {
      const data = (''' + _DETAIL_SCAN_JS + ''')(null, [labels, [], false]);
      if (!data) return data === null;
      if (!data[2].length) return !expanded;
      return data[2].some(([,lines,choices]) => {
        if (line === null) return !lines.length;
        if (lines.length === 1) return Number(lines[0].replace(',', '.')) === Number(line);
        if (!isHcp || lines.length) return false;
        const want = Number(line);
        return choices.some(([,,txt]) => {
          const m = txt.trim().replace(/\\s+/g, ' ').toLowerCase().match(/^hc\\s*([12])\\s+([+-]?[0-9]+(?:[.,][0-9]+)?)\\s+/);
          if (!m) return false;
          const v = Number(m[2].replace(',', '.'));
          return (m[1] === '1' && v === want) || (m[1] === '2' && v === -want);
        });
      });
    }''', [list(spec.group_labels), str(spec.line) if spec.line is not None else None, expanded, is_hcp], remaining * 60)


MONACOBET_DRY_RUN_SELECTORS = ActiveSelectorMap(
    bookmaker='MonacoBetSK',
    dom_source='Live R27b DualSoft OOPIF betslip DOM (kurzy.monacobet.sk + ibet-monaco.dualsoft.bet)',
    logged_in_indicators=(_MONACOBET_USER_ICON,),
    guest_text_markers=('Prihlásiť sa', 'Prihlásiť'),
    selection_candidates=('ds-match-special ds-odd button.odd-btn', 'ds-es-match-desk ds-odd button.odd-btn'),
    betslip_wrapper=('ds-ticket .ticket-wrapper', 'ds-ticket'),
    betslip_leg=('ds-ticket-match .ticket-match--wrapper',),
    betslip_match=('.ticket-match-teams',),
    betslip_selection=('.ticket-match-tip',),
    betslip_odds=('.ticket-match-tip', 'ds-ticket-odd'),
    betslip_suspended=('.suspended', '[data-suspended="true"]'),
    betslip_empty_markers=('div.empty-ticket--wrapper',),
    betslip_empty_texts=('Kliknutím na kurz začnete stávkovať',),
    require_empty_marker_before_pick=True,
    betslip_count=('span.ticket-header--matches-nmb',),
    betslip_remove_marker=('div.ticket-match-close-btn',),
    betslip_stake_input=('input.ticket-payin-input-field[type="number"][id="change"]',),
    betslip_payout=('.ticket-details-max-win',),
    submit_button=('button.ticket-payin-btn',),
    unsafe_action_selectors=UNSAFE_ACTION_SELECTORS['MonacoBetSK'],
)


def _split_event_teams(event_name: str | None) -> tuple[str, str] | None:
    if not isinstance(event_name, str):
        return None
    for sep in (' – ', ' - '):
        parts = event_name.split(sep)
        if len(parts) == 2:
            home, away = parts[0].strip(), parts[1].strip()
            if home and away:
                return home, away
    return None


def _parse_monaco_tip_detail(raw: str | None) -> tuple[str | None, str | None, Decimal | None, object]:
    """Parse DualSoft ``.ticket-match-tip`` text into ``(market_label, tip_token, line_decimal, odd_decimal)``.

    Supports both legacy 1X2 (``"Výsledok zápasu • 1 8.70"``, ``"Výsledok zápasu • 1\\n1.43"``)
    and multi-line non-1X2 DualSoft format (``"Počet gólov hostí v zápase\\n•\\nMenej\\n0.5\\n  6.88  "``).
    """
    if not isinstance(raw, str):
        return None, None, None, None
    tokens = [tok.strip() for ln in raw.replace('\xa0', ' ').splitlines() for tok in ln.split('•') if tok.strip()]
    if not tokens:
        return None, None, None, None
    odd_val = None if any(ch.isspace() for ch in tokens[-1]) else parse_odds_decimal(tokens[-1])
    if odd_val is not None:
        tokens = tokens[:-1]
    else:
        last_parts = tokens[-1].split()
        if len(last_parts) >= 2:
            tail_odd = parse_odds_decimal(last_parts[-1])
            if tail_odd is not None:
                odd_val = tail_odd
                tokens[-1] = ' '.join(last_parts[:-1]).strip()
                if not tokens[-1]:
                    tokens = tokens[:-1]
    if len(tokens) == 2:
        m_inline = _MONACOBET_INLINE_LINE_RE.fullmatch(tokens[1])
        if m_inline:
            line_val = _parse_strict_line(m_inline.group(2))
            if line_val is not None:
                return tokens[0], m_inline.group(1).strip(), line_val, odd_val
        return tokens[0], tokens[1], None, odd_val
    if len(tokens) == 3:
        line_val = _parse_strict_line(tokens[2])
        if line_val is not None:
            return tokens[0], tokens[1], line_val, odd_val
        return None, None, None, odd_val
    if len(tokens) == 1:
        return None, tokens[0], None, odd_val
    return None, None, None, odd_val


def _parse_monaco_tip_parts(raw: str | None) -> tuple[str | None, str | None, object]:
    """Parse DualSoft ``.ticket-match-tip`` text into (market_label, tip_token, odd_decimal)."""
    market_label, tip_token, _line_val, odd_val = _parse_monaco_tip_detail(raw)
    return market_label, tip_token, odd_val


def _is_dualsoft_origin_url(url: str) -> bool:
    if not isinstance(url, str) or not url:
        return False
    parsed = urlsplit(url)
    allowed = urlsplit(_MONACOBET_ALLOWED_ORIGIN)
    return parsed.scheme == allowed.scheme and parsed.netloc == allowed.netloc


def _route(url):
    parsed = urlsplit(url or '')
    return parsed._replace(query=''), sorted(parse_qsl(parsed.query, keep_blank_values=True))


_NATIVE_URL = ActiveCdpPageDriver.url
_GATE_PROBES = ('#main-frame-error', 'body.neterror', 'input[type="password"]',
                *(sel for group, _ in _GATE_GROUPS.values() for sel in group))
_GATE_UNION = ','.join(_GATE_PROBES)
_SESSION_UNION = ','.join(SESSION_DENIAL_SELECTORS)


def _current_url(driver):
    # The generic URL property falls back to the last known URL on CDP failure.
    if type(driver).url is not _NATIVE_URL:
        return driver.url
    tree = driver._send('Page.getFrameTree').get('frameTree') or {}
    return (tree.get('frame') or {}).get('url') or ''


class _MonacoFrame(ActiveCdpPageDriver):
    """Reuse only node handles in this document. Never cache values, hit proofs or input."""

    def __init__(self, portal, **kwargs):
        self.portal = portal
        self._nodes = {}
        self._handles = set()
        self._group = 'monaco-' + kwargs['session_id']
        self._invalid = False
        self._opened_url = None
        self._cursor = len(getattr(portal.top_driver._client, '_events', ()))
        self._children = set()
        super().__init__(portal.top_driver._client, **kwargs)
        self._pin_events()
        self._input_guard = self._before_press

    def _pin_events(self):
        # drain_events/pump_events clear the same list in place. Length alone cannot
        # distinguish a drain followed by a refill, even if the cursor was zero.
        events = getattr(self._client, '_events', None)
        if events is None:
            return
        if not events:
            # Request real lifecycle events on our private session, never inject a marker.
            self._send('Page.setLifecycleEventsEnabled', {'enabled': True})
            self._send('Page.setLifecycleEventsEnabled', {'enabled': False})
        self._anchor = events[0] if events else None
        # Frames attached before this point have no event left to prove their parent.
        for driver in (self.portal.top_driver, self):
            trees = list((driver._send('Page.getFrameTree').get('frameTree') or {}).get('childFrames') or ())
            while trees:
                tree = trees.pop()
                self._children.add(tree['frame']['id'])
                trees += tree.get('childFrames') or ()

    def release_nodes(self):
        if self._nodes:
            self._nodes.clear()
            self._handles.clear()
            with suppress(BrowserDriverError):
                super()._send('Runtime.releaseObjectGroup', {'objectGroup': self._group})

    def _invalidate_doc_cache(self):
        self.release_nodes()
        super()._invalidate_doc_cache()
        self._input_guard = self._before_press

    def goto(self, url, **kwargs):
        if self.portal.bound_frame is not None or not self.current():
            raise BrowserDriverError('Stale MonacoBet frame')
        # The shared navigation consumes the old event queue and verifies the new response.
        response = super().goto(url, **kwargs)
        self._cursor = 0
        self._opened_url = url
        if response.error_text or (response.status is not None and response.status >= 400):
            self._invalid = True
        else:
            self._pin_events()
        return response

    def _router_echo(self, method, params):
        # Angular's first navigation rewrites the URL we just opened to itself, ~200 ms after
        # DOMContentLoaded: startedLoading + navigatedWithinDocument in the same document.
        # Only before binding, only this frame, only the same route (query order aside). A real document
        # change still arrives as frameNavigated/documentUpdated; the detail header is proved afterwards.
        if (self._opened_url is None or self.portal.bound_frame is not None
                or params.get('frameId') != self.portal._oopif_target_id):
            return False
        return method == 'Page.frameStartedLoading' or _route(params.get('url')) == _route(self._opened_url)

    def _nested(self, frame_id):
        # Chat, consent or ad frames inside either page load at any time and leave our document alone.
        # Only a frame with a proven parent counts; an unknown one invalidates.
        target = self.portal._oopif_target_id
        return bool(target) and frame_id != target and frame_id in self._children

    def current(self):
        # Observe the client's pending events, never drain events belonging to the broker.
        events = getattr(self._client, '_events', ())
        if (self._invalid or self._cursor > len(events) or getattr(self._client, 'is_broken', False)
                or (hasattr(self, '_anchor') and (not events or events[0] is not self._anchor))):
            if not self._invalid:
                self.portal.frame_loss = 'event_queue_reset'
            self._invalid = True
            return False
        while self._cursor < len(events):
            event = events[self._cursor]
            self._cursor += 1
            method, sid = event.get('method'), event.get('sessionId')
            params = event.get('params') or {}
            sessions = (self._session_id, self.portal.top_driver._session_id)
            if method == 'Target.detachedFromTarget' and params.get('sessionId') in sessions:
                self._invalid = True
            elif sid in sessions:
                if method in ('Inspector.detached', 'Inspector.targetCrashed', 'DOM.documentUpdated'):
                    self._invalid = True
                elif method == 'Page.frameNavigated':
                    frame = params.get('frame') or {}
                    self._invalid = not frame.get('parentId') or frame.get('id') == self.portal._oopif_target_id
                elif method == 'Page.frameAttached':
                    if params.get('frameId') and params.get('parentFrameId'):
                        self._children.add(params['frameId'])
                elif method == 'Page.frameDetached':
                    self._invalid = params.get('frameId') == self.portal._oopif_target_id
                elif method in ('Page.navigatedWithinDocument', 'Page.frameStartedLoading'):
                    self._invalid = not self._nested(params.get('frameId')) and (
                        sid != self._session_id or not self._router_echo(method, params))
                elif method == 'Network.responseReceived':
                    status = (params.get('response') or {}).get('status')
                    rtype = params.get('type')
                    if (status == 403 and rtype == 'Script' and sid == self._session_id
                            and self._script_denial_tolerated(params)):
                        continue
                    self._invalid = status in (401, 403, 407, 429) or (
                        rtype == 'Document' and isinstance(status, int) and status >= 400)
            if self._invalid:
                # Names only, never a URL: tells a real document change from an over-strict rule.
                status = (params.get('response') or {}).get('status')
                self.portal.frame_loss = ':'.join(map(str, filter(None, (
                    method, 'frame' if sid == self._session_id else 'top', params.get('type'), status,
                    self.portal.bound_frame is self and 'bound'))))
                return False
        return True

    def _script_denial_tolerated(self, params):
        # One separable rule (independently audited): a 403 on a Script resource alone never
        # drops the offer frame. While binding it is only noted: binding afterwards must
        # prove the same frame, matchCode in the URL, a visible account and the match header
        # (_ensure_detail_view is the only path that sets bound_frame), so a real document
        # or session change still fails the leg there. After binding the frame document,
        # the frame itself and the match header must all be re-proved unchanged; any missing
        # proof keeps the fail-closed invalidation. Script + 403 only: every other type and
        # all 401/407/429 still invalidate before and after binding. No URL is recorded.
        response = params.get('response') or {}
        url = response.get('url')
        doc_url = self.portal._oopif_target_url
        same_origin = False
        if isinstance(url, str) and isinstance(doc_url, str) and url and doc_url:
            a, b = urlsplit(url), urlsplit(doc_url)
            same_origin = (a.scheme, a.netloc) == (b.scheme, b.netloc)
        bound = self.portal.bound_frame is not None
        note = {'type': params.get('type'), 'status': response.get('status'),
                'same_origin': same_origin, 'bound': bound}
        if not bound:
            if self.portal.binding:
                self.portal.frame_diagnostics.append(note)
            return self.portal.binding
        proof = self.portal.header_proof
        ok = False
        if self.portal._oopif_driver is self and isinstance(doc_url, str) and doc_url and callable(proof):
            try:
                ok = _current_url(self) == doc_url and proof() is True
            except Exception:
                ok = False
        if ok:
            self.portal.frame_diagnostics.append(note)
        return ok

    def bound_url(self):
        # The Page/DOM domains are enabled for both sessions. Only use the target URL
        # between proofs on clients retaining the events since the most recent proof.
        if self.portal.bound_frame is self and hasattr(self._client, '_events'):
            return self.portal._oopif_target_url if self.current() else ''
        return _current_url(self)

    def _before_press(self):
        # Don't detach here: the armed fence still needs cancel/stop on a veto.
        if (not self.current() or self.portal._oopif_driver is not self
                or not self.portal._owner_current(require_url=True)
                or _current_url(self) != self.portal._oopif_target_url):
            return False
        node = self.portal.top_driver._send('DOM.describeNode', {'nodeId': self.portal._owner._node_id, 'depth': 0})
        return node.get('node', {}).get('frameId') == self.portal._oopif_target_id and self.current()

    def _send(self, method, params=None, *, timeout=None):
        if method.startswith('Input.') and params.get('type') not in ('mouseReleased', 'keyUp'):
            if not self.current() or (method == 'Input.insertText' and not self._before_press()):
                raise BrowserDriverError('MonacoBet frame or access changed')
        # ActiveCdpElement normally resolves/releases the same node for each individual read.
        # Group only plain DOM handles; the fence's closure still has its own check/stop/release.
        if method == 'DOM.resolveNode' and params.keys() == {'nodeId'} and self.portal.preparing:
            node_id = params['nodeId']
            if node_id not in self._nodes:
                result = super()._send(method, {**params, 'objectGroup': self._group}, timeout=timeout)
                handle = (result.get('object') or {}).get('objectId')
                if not handle:
                    raise BrowserDriverError('No MonacoBet node handle')
                self._handles.add(handle)
                self._nodes[node_id] = result
            return self._nodes[node_id]
        if method == 'Runtime.releaseObject' and params['objectId'] in self._handles:
            return {}
        return super()._send(method, params, timeout=timeout)


_TWO_FA = ','.join(MONACOBET_DRY_RUN_SELECTORS.two_fa_selectors)


@dataclass(frozen=True, repr=False)
class _GateBody:
    text: str

    def inner_text(self):
        return self.text

    def text_content(self):
        return self.text


def _gate_reader(driver, url=None):
    reader = _MemoReadOnlyDriver(driver, initial_url=url)
    status = 0
    # Negative proof only, scoped to this gate. Hits use the original reader's ordering/visibility.
    if type(driver).query_all is ActiveCdpPageDriver.query_all:
        title, text, status, clear, no_otp, no_guest, ticket, no_session_nodes = _eval_page_js(
            driver, '''([gate, otp, guest, session]) => {
          ''' + _IS_VIS_JS + '''
          const title = document.querySelector('title'), body = document.querySelector('body');
          return [title?.innerText ?? title?.textContent ?? '', body?.innerText,
                  performance.getEntriesByType('navigation')[0]?.responseStatus || 0,
                  !document.querySelector(gate), !document.querySelector(otp), !document.querySelector(guest),
                  Array.from(document.querySelectorAll('ds-ticket .ticket-wrapper')).filter(isVis).length === 1,
                  document.querySelector(session) === null];
        }''', [_GATE_UNION, _TWO_FA, _MONACOBET_LOGIN_TOGGLE, _SESSION_UNION])
        reader._cache['ticket_ready'] = ticket
        reader._cache['no_session_nodes'] = no_session_nodes is True
        if clear is True:
            for sel in _GATE_PROBES:
                reader._cache['qsa', sel] = []
        if no_otp is True:
            reader._cache['qsa', _TWO_FA] = []
        if no_guest is True:
            reader._cache['qsa', _MONACOBET_LOGIN_TOGGLE] = []
        reader._title = title
        # Empty innerText still needs the ordinary textContent fallback in the WAF reader.
        if text:
            reader._cache['qsa', 'body'] = [_GateBody(text)]
    return reader, status


class _MonacoCdpCompositeDriver:
    """Keep navigation/screenshots on the portal; attach DOM queries to the single DualSoft OOPIF."""

    def __init__(self, top_driver: ActiveCdpPageDriver) -> None:
        self._top = top_driver
        self._oopif_target_id: str | None = None
        self._oopif_target_url: str | None = None
        self._oopif_session_id: str | None = None
        self._oopif_driver: ActiveCdpPageDriver | None = None
        self._owner = None
        self._owner_handle = None
        self.preparing = False
        self.health_reader = None
        self.health_portal = None
        self.bound_frame = None
        self.frame_loss = None
        self.frame_diagnostics = []
        self.header_proof = None
        self.binding = False  # True only while a selection search that must end in a full proof runs.

    @property
    def top_driver(self) -> ActiveCdpPageDriver:
        return self._top

    @property
    def url(self) -> str:
        frame = self._oopif_driver
        if isinstance(frame, _MonacoFrame) and hasattr(self._top._client, '_events'):
            if not frame.current() or self._owner._document is not self._top._document:
                return ''
            # Top URL is proved on every health check and again at the actual press.
            return _PORTAL
        return _current_url(self._top)

    def title(self) -> str:
        return self._top.title()

    def top_query_all(self, selector: str):
        return self._top.query_all(selector)

    def detach_oopif(self) -> None:
        sid = self._oopif_session_id
        if isinstance(self._oopif_driver, _MonacoFrame):
            self._oopif_driver._invalid = True
            self._oopif_driver._invalidate_doc_cache()
        if self._owner_handle:
            with suppress(BrowserDriverError):
                self._top._send('Runtime.releaseObject', {'objectId': self._owner_handle})
            self._owner_handle = None
        self._oopif_target_id = None
        self._oopif_target_url = None
        self._oopif_session_id = None
        self._oopif_driver = None
        self._owner = None
        self.header_proof = None
        if sid:
            try:
                self._top._client.send('Target.detachFromTarget', {'sessionId': sid})
            except Exception:
                pass

    def read_frame(self):
        """Passive reads between proofs may use the pinned session, never select another target."""
        if isinstance(self.bound_frame, _MonacoFrame):
            frame = self.bound_frame
            return frame if frame is self._oopif_driver and frame.current() else None
        return self.oopif()

    def _owner_current(self, *, require_url=False):
        if not self._oopif_driver.current() or self._owner._document is not self._top._document:
            return False
        reply = self._top._send('Runtime.callFunctionOn', {
            'objectId': self._owner_handle, 'returnByValue': True,
            'arguments': [{'value': _PORTAL}],
            'functionDeclaration': '''function(portal) {
              ''' + _IS_VIS_JS + '''
              const owners = document.querySelectorAll('iframe#dynamicIframe');
              if (!this.isConnected || owners.length !== 1 || owners[0] !== this || !isVis(this)) return false;
              return location.href === portal ? true : null;
            }''',
        })
        result = reply.get('result') or {}
        if result.get('value') is True:
            return True
        if result.get('subtype') != 'null':
            return False
        return (_current_url(self._top) if require_url else self.url) == _PORTAL

    def oopif(self) -> ActiveCdpPageDriver | None:
        try:
            if self._owner_handle:
                single = self._owner_current()
            elif self.bound_frame is not None and not self._oopif_driver:
                return None
            elif self.url != _PORTAL:
                single = False
            else:
                single = _eval_page_js(self._top, '''() => {
                  ''' + _IS_VIS_JS + '''
                  return Array.from(document.querySelectorAll('iframe#dynamicIframe')).filter(isVis).length === 1;
                }''')
                if single is _JS_UNSUPPORTED:
                    single = sum(el.is_visible() for el in self._top.query_all('iframe#dynamicIframe')) == 1
            if single is not True:
                self.detach_oopif()
                return None
            infos = self._top._client.send('Target.getTargets').get('targetInfos') or ()
        except BrowserDriverError:
            self.detach_oopif()
            return None
        matches = [
            t for t in infos
            if isinstance(t, dict)
            and t.get('type') == 'iframe'
            and t.get('targetId')
            and _is_dualsoft_origin_url(str(t.get('url') or ''))
        ]
        if len(matches) != 1:
            self.detach_oopif()
            return None
        target_id = str(matches[0]['targetId'])
        target_url = str(matches[0]['url'])
        if self.bound_frame is not None and (self._oopif_driver is not self.bound_frame
                                             or target_id != self._oopif_target_id):
            self.detach_oopif()
            return None
        if self._owner_handle:
            frame = self._oopif_driver
            if (not frame.current() or target_id != self._oopif_target_id
                    or (self.bound_frame is not None and target_url != self._oopif_target_url)):
                self.detach_oopif()
                return None
            self._oopif_target_url = target_url
            return frame
        # The target list is browser-wide. A still-open iframe can lose its role to a different node.
        owner = None
        if type(self._top).url is _NATIVE_URL:
            owners = self._top.query_all('iframe#dynamicIframe')
            if len(owners) != 1:
                self.detach_oopif()
                return None
            owner = owners[0]
        if self._oopif_target_id == target_id and self._oopif_driver is not None:
            if target_url != self._oopif_target_url:
                self._oopif_target_url = target_url
                self._oopif_driver._url = target_url
            return self._oopif_driver
        self.detach_oopif()
        try:
            if owner is not None:
                node = self._top._send('DOM.describeNode', {'nodeId': owner._node_id, 'depth': 0})
                if node.get('node', {}).get('frameId') != target_id:
                    return None
                self._owner = owner
            attached = self._top._client.send(
                'Target.attachToTarget',
                {'targetId': target_id, 'flatten': True},
            )
            session_id = attached.get('sessionId')
            if not isinstance(session_id, str) or not session_id:
                return None
            try:
                if owner is not None:
                    handle = self._top._send('DOM.resolveNode', {'nodeId': owner._node_id})
                    self._owner_handle = handle['object']['objectId']
                    oopif_driver = _MonacoFrame(self, session_id=session_id, url=target_url)
                else:
                    oopif_driver = ActiveCdpPageDriver(self._top._client, session_id=session_id, url=target_url)
            except Exception:
                try:
                    self._top._client.send('Target.detachFromTarget', {'sessionId': session_id})
                except Exception:
                    pass
                self.detach_oopif()
                return None
        except BrowserDriverError:
            return None
        self._oopif_target_id = target_id
        self._oopif_target_url = target_url
        self._oopif_session_id = session_id
        self._oopif_driver = oopif_driver
        return oopif_driver

    def goto(self, url: str, *, timeout_ms: int = 20000) -> NavigationResponse:
        self.detach_oopif()
        enable = getattr(self._top, 'ensure_network_enabled', None)
        if (enable is not None and enable() is not True) or getattr(self._top._client, 'is_broken', False):
            return NavigationResponse(url, error_text='cdp_transport_broken')
        if url == _PORTAL and type(self._top).url is _NATIVE_URL and self.url == url:
            # Warm slots get a fresh adapter. Reuse the document, never a previous session or login.
            status = _eval_page_js(self._top, '''url => {
              const n = performance.getEntriesByType('navigation')[0];
              if (!n || !('responseStatus' in n)) return 'unsupported';
              if (n.responseStatus >= 400) return n.responseStatus;
              return n.name === url && !n.redirectCount && document.readyState !== 'loading'
                ? n.responseStatus : null;
            }''', url)
            if status == 'unsupported':
                return self._top.goto(url, timeout_ms=timeout_ms)
            if isinstance(status, int) and (status == 200 or status >= 400):
                return NavigationResponse(url, status=status)
            return NavigationResponse(url, error_text='unverified_warm_document')
        return self._top.goto(url, timeout_ms=timeout_ms)

    def park_blank(self, *, timeout_ms: int = 5000) -> str:
        self.detach_oopif()
        return self._top.park_blank(timeout_ms=timeout_ms)

    def query_all(self, selector: str):
        if self.health_reader is not None:
            return self.health_reader.query_all(selector)
        frame = self.read_frame()
        return frame.query_all(selector) if frame is not None else []

    def session_nodes(self, selector: str):
        # Login comes from the portal, ticket readiness from the frame. Either
        # document can contradict it. Only a proven empty union avoids a strict read.
        for reader in (self.health_portal, self.health_reader):
            if reader is None:
                raise BrowserDriverError('Missing MonacoBet session gate')
            if selector in SESSION_DENIAL_SELECTORS and reader._cache.get('no_session_nodes') is True:
                continue
            yield from reader.session_nodes(selector)

    def outer_html(self, selector: str | None = None) -> str:
        frame = self.read_frame()
        if frame is None and self.bound_frame is not None:
            return ''
        return frame.outer_html(selector) if frame is not None else self._top.outer_html(selector)

    def screenshot(self, *, full_page: bool = False) -> bytes:
        return self._top.screenshot(full_page=full_page)

    def wait_ms(self, ms: int) -> None:
        for reader in (self.health_portal, self.health_reader):
            if reader is not None:
                reader._cache.pop('no_session_nodes', None)
        self._top.wait_ms(ms)

    def readonly_page_view(self):
        if self.health_reader is not None:
            return ReadOnlyDriverPageView(self.health_reader)
        frame = self.oopif()
        return ReadOnlyDriverPageView(_gate_reader(frame)[0]) if frame is not None else self._top.readonly_page_view()


MONACOBET_BALANCE_SELECTORS = (
    'a.shf-button[data-test-role="menu__toggle menu__toggle--player"] [class*="balance" i]',
    'a.shf-button[data-test-role="menu__toggle menu__toggle--player"] [class*="money" i]',
    'header [data-test-role~="player-account__balance--money"]',
    'a.shf-button[data-test-role="menu__toggle menu__toggle--player"]',
)


class MonacoBetDryRunAdapter(BaseBrowserExecutionAdapter):
    """Preparation-only CDP OOPIF adapter for MonacoBetSK DualSoft. Never submit or cancel."""

    BOOKMAKER = 'MonacoBetSK'
    _payout_may_blur = True
    _miss = 'selection_not_found'
    # A slip row carries no fixture ID, only a short number that may be reused. That cannot prove a leg
    # left by an earlier attempt is ours, so such a leg stays: BETSLIP_NOT_EMPTY until someone removes it.
    clear_owned_leg = None

    def __init__(self, driver, **kwargs):
        if not isinstance(driver, ActiveCdpPageDriver):
            raise TypeError('Expected managed CDP slot')
        self._composite = _MonacoCdpCompositeDriver(driver)
        super().__init__(
            self._composite,
            bookmaker=self.BOOKMAKER,
            selectors=MONACOBET_DRY_RUN_SELECTORS,
            **kwargs,
        )
        self._event_id = self._match_url = self._target = None
        self._header_blocked = None
        self._miss_diag: dict | None = None
        self._target_line: Decimal | None = None
        self._detail_spec: _MonacoMarketSpec | None = None
        self._target_group_labels: frozenset[str] = frozenset()
        self._target_outcome_kind: str | None = None
        self._suppress_audit_io = False

    def _clear_target(self) -> None:
        self._target = None
        self._detail_spec = None
        self._target_line = None
        self._target_group_labels = frozenset()
        self._target_outcome_kind = None

    def detach_oopif(self) -> None:
        self._composite.detach_oopif()

    def _safe_screenshot(self):
        if self._suppress_audit_io:
            return None
        return super()._safe_screenshot()

    def _capture_dom_html(self, selectors=()):
        if self._suppress_audit_io:
            return None
        from ..audit import sanitize_dom_html
        auth_selectors = {
            _MONACOBET_PLAYER_TOGGLE,
            _MONACOBET_USER_ICON,
            _MONACOBET_LOGIN_TOGGLE,
            'header',
            *self._selectors.logged_in_indicators,
            *self._selectors.logged_out_indicators,
        }
        if selectors and any(sel in auth_selectors for sel in selectors):
            ordered = []
            guest_first = _MONACOBET_LOGIN_TOGGLE in selectors and not any(
                sel in self._selectors.logged_in_indicators for sel in selectors
            )
            priority = (
                (_MONACOBET_LOGIN_TOGGLE, 'header', *selectors)
                if guest_first
                else (_MONACOBET_USER_ICON, _MONACOBET_PLAYER_TOGGLE, 'header', *selectors)
            )
            for sel in priority:
                if sel and sel not in ordered:
                    ordered.append(sel)
            # Project only the matched selector. Even sanitized outerHTML can contain account attributes.
            top = self._composite.top_driver
            matched = _eval_page_js(top, 'sels => sels.find(s => document.querySelector(s)) || null', ordered)
            if matched is _JS_UNSUPPORTED:
                matched = None
                for sel in ordered:
                    try:
                        if top.outer_html(sel):
                            matched = sel
                            break
                    except BrowserDriverError:
                        continue
            if matched == _MONACOBET_USER_ICON:
                return '<span>monacobet-icon--user [redacted]</span>'
            if matched == _MONACOBET_PLAYER_TOGGLE:
                return '<a>menu__toggle--player [redacted]</a>'
            if matched == _MONACOBET_LOGIN_TOGGLE:
                return '<a>menu__toggle--login [redacted]</a>'
            if matched == 'header':
                return '<header>[redacted]</header>'
            return None
        # For non-auth OOPIF diagnostics, avoid dumping the full 283 KB OOPIF document.
        for sel in selectors:
            if not sel:
                continue
            try:
                html = self._composite.outer_html(sel)
            except Exception:
                continue
            if html:
                sanitized, _truncated = sanitize_dom_html(html, max_bytes=_MONACOBET_MAX_DOM_SNIPPET_BYTES)
                return sanitized or None
        pieces = []
        for sel in _MONACOBET_COMPACT_DOM_SELECTORS:
            try:
                html = self._composite.outer_html(sel)
            except Exception:
                continue
            if html:
                sanitized, _truncated = sanitize_dom_html(html, max_bytes=_MONACOBET_MAX_DOM_SNIPPET_BYTES)
                if sanitized:
                    pieces.append(sanitized)
        if not pieces:
            return None
        combined, _truncated = sanitize_dom_html('\n'.join(pieces), max_bytes=_MONACOBET_MAX_DOM_SNIPPET_BYTES)
        return combined or None

    def _on_event(self) -> bool:
        return self._composite.url == _PORTAL

    def _top_account_snapshot(self, selectors=()):
        # Only the login check requests amount candidates. Other probes read no account text.
        if not self._on_event():
            return None
        return _eval_page_js(self._composite.top_driver, '''([toggle, icon, sels]) => {
          ''' + _IS_VIS_JS + _SESSION_BALANCE_ROWS_JS + '''
          const t = document.querySelectorAll(toggle), i = document.querySelectorAll(icon);
          if (t.length !== 1 || !isVis(t[0]) || t[0].hasAttribute('disabled')
            || (t[0].getAttribute('aria-disabled') || '').trim().toLowerCase() === 'true'
            || i.length !== 1 || !isVis(i[0])) return null;
          return balanceRows(sels);
        }''', [_MONACOBET_PLAYER_TOGGLE, _MONACOBET_USER_ICON, selectors])

    def _top_account_visible(self) -> bool:
        snapshot = self._top_account_snapshot()
        if snapshot is not _JS_UNSUPPORTED:
            return isinstance(snapshot, list)
        toggles = self._composite.top_query_all(_MONACOBET_PLAYER_TOGGLE)
        if len(toggles) != 1 or not toggles[0].is_visible() or not toggles[0].is_enabled():
            return False
        icons = self._composite.top_query_all(_MONACOBET_USER_ICON)
        return len(icons) == 1 and icons[0].is_visible()

    def _detect_2fa_challenge(self, body_low):
        reader = self._composite.health_reader
        frame = reader._driver if reader is not None else self._composite.oopif()
        if frame is None:
            return 'unexpected_frame_chain'
        if reader is None or reader._cache.get(('qsa', _TWO_FA)) != []:
            return super()._detect_2fa_challenge(body_low)
        return next((f'2fa_text:{m}' for m in _TWO_FA_TEXT_MARKERS if m in body_low), None)

    def check_session_health(self, **kwargs):
        result = self._check_session_health(**kwargs)
        # The login link can render after the first look; only a missing account may be asked again.
        if result.detail == 'logged_in_indicator_missing' and self._login_link_visible():
            result = self._check_session_health(**kwargs)
        if result.detail == 'logged_in_indicator_missing':
            missing = ('ticket' if self._composite.oopif() is not None else 'frame') if self._top_account_visible() else 'account'
            result = replace(result, metadata={**result.metadata, 'missing': missing})
        return result

    def _login_link_visible(self):
        return any(el.is_visible() for el in self._composite.top_driver.query_all(_MONACOBET_LOGIN_TOGGLE))

    def _check_session_health(self, **kwargs):
        raw_meta = kwargs.get('response_meta')
        meta = raw_meta if isinstance(raw_meta, Mapping) else {}
        client = getattr(self._composite.top_driver, '_client', None)
        is_broken = bool(getattr(client, 'is_broken', False))
        error_text = str(meta.get('error_text') or '').strip()
        status = meta.get('status')
        reason = None
        suppress_audit_io = False
        if is_broken or error_text:
            reason = 'transport_error'
            suppress_audit_io = True
        elif isinstance(status, int) and not isinstance(status, bool) and 500 <= status <= 599:
            reason = f'http_{status}'
            suppress_audit_io = True
        elif _current_url(self._composite.top_driver) != _PORTAL:
            reason = 'unexpected_portal_url'
        else:
            top_reader, top_status = _gate_reader(self._composite.top_driver, _PORTAL)
            if top_status >= 400 and not (isinstance(status, int) and status >= 400):
                status = top_status
                kwargs['response_meta'] = {**meta, 'status': status}
            top_gate = detect_access_gate(ReadOnlyDriverPageView(top_reader), self.bookmaker)
            if top_gate.blocked or top_gate.signals.has_login_input:
                reason = top_gate.kind.value if top_gate.blocked else 'login_input'
            elif any(el.is_visible() for el in top_reader.query_all(_TWO_FA)):
                reason = 'two_factor_challenge'
            elif isinstance(status, int) and status >= 400:
                return super().check_session_health(**kwargs)
            elif any(el.is_visible() for el in top_reader.query_all(_MONACOBET_LOGIN_TOGGLE)):
                if self._top_account_visible():
                    reason = 'conflicting_session'
                else:
                    seq = None
                    if kwargs.get('record_audit', True):
                        try:
                            dom_html = self._capture_dom_html(
                                (_MONACOBET_LOGIN_TOGGLE, 'header', *self._selectors.logged_out_indicators)
                            )
                            seq = self._record_audit(
                                audit=kwargs.get('audit'),
                                leg=kwargs.get('leg'),
                                state=kwargs.get('state', 'SESSION_CHECK'),
                                action='check_login',
                                selector=_MONACOBET_LOGIN_TOGGLE,
                                outcome=SessionHealthStatus.LOGGED_OUT.value,
                                error_code=AnomalyCode.LOGGED_OUT.value,
                                error='monacobet_guest_detected',
                                dom_snapshot=dom_html,
                                meta={
                                    'logged_in': False,
                                    'status': SessionHealthStatus.LOGGED_OUT.value,
                                    'anomaly_code': AnomalyCode.LOGGED_OUT.value,
                                    'balance_present': False,
                                },
                            )
                        except Exception:
                            seq = None
                    return SessionHealthResult(
                        self.BOOKMAKER,
                        SessionHealthStatus.LOGGED_OUT,
                        False,
                        False,
                        needs_attention=False,
                        attention_reason=None,
                        detail='monacobet_guest_detected',
                        checked_at=self._now(kwargs.get('observed_at')),
                        audit_step_seq=seq,
                        anomaly_code=AnomalyCode.LOGGED_OUT,
                        page_url=self._composite.url,
                    )
            else:
                frame = self._composite.oopif()
                if frame is None:
                    reason = 'unexpected_frame_chain'
                else:
                    # One gate, one body. Never carry this cache over a wait, click or another check.
                    verified_url = self._composite._oopif_target_url if isinstance(frame, _MonacoFrame) else _current_url(frame)
                    reader, frame_status = _gate_reader(frame, verified_url)
                    if frame_status >= 400:
                        kwargs['response_meta'] = {**meta, 'status': frame_status}
                    self._composite.health_portal = top_reader
                    self._composite.health_reader = reader
                    try:
                        return super().check_session_health(**kwargs)
                    finally:
                        self._composite.health_portal = self._composite.health_reader = None
        seq = None
        if kwargs.get('record_audit', True):
            prev_suppress = self._suppress_audit_io
            self._suppress_audit_io = suppress_audit_io
            try:
                seq = self._record_audit(
                    audit=kwargs.get('audit'),
                    leg=kwargs.get('leg'),
                    state=kwargs.get('state', 'SESSION_CHECK'),
                    action='check_login',
                    outcome='needs_attention',
                    error=reason,
                    dom_snapshot=None if suppress_audit_io else '<header>[redacted]</header>',
                )
            except Exception:
                seq = None
            finally:
                self._suppress_audit_io = prev_suppress
        status_int = status if isinstance(status, int) and not isinstance(status, bool) else None
        result_meta = {'http_status': status_int} if status_int is not None else {}
        return SessionHealthResult(
            self.bookmaker,
            SessionHealthStatus.NEEDS_ATTENTION,
            False,
            False,
            needs_attention=True,
            attention_reason=reason,
            detail=reason,
            checked_at=self._now(kwargs.get('observed_at')),
            audit_step_seq=seq,
            metadata=result_meta,
        )

    def _rebind_health_reader(self, frame):
        """Hydration replaced the frame mid-check. That is no proof of logout: repeat every gate on the new one."""
        if self._composite.bound_frame is not None:
            return False
        url = self._composite._oopif_target_url if isinstance(frame, _MonacoFrame) else _current_url(frame)
        reader, status = _gate_reader(frame, url)
        self._composite.health_reader = reader
        gate = detect_access_gate(ReadOnlyDriverPageView(reader), self.bookmaker)
        if status >= 400 or gate.blocked or gate.signals.has_login_input:
            return False
        body = next(iter(reader.query_all('body')), None)
        return self._detect_2fa_challenge((body.inner_text() if body else '').lower()) is None

    def _read_logged_in_and_balance(self):
        # Poll briefly while top-frame player toggle and DualSoft OOPIF block wrapper hydrate after cold goto.
        for attempt in range(70):
            amounts = self._top_account_snapshot(MONACOBET_BALANCE_SELECTORS)
            visible = self._top_account_visible() if amounts is _JS_UNSUPPORTED else isinstance(amounts, list)
            frame = self._composite.read_frame() if visible else None
            bound = self._composite.bound_frame
            if frame is None and bound is not None and (
                    visible or (isinstance(bound, _MonacoFrame) and not bound.current())):
                # The bound frame is gone: fail fast. A missing account header alone
                # keeps the bounded poll below (late hydration).
                return False, None, None, None
            ready = False
            if frame is not None:
                reader = self._composite.health_reader
                if attempt == 0 and reader is not None and reader._driver is frame and reader._cache.get('ticket_ready'):
                    ready = True
                else:
                    ready = _eval_page_js(frame, '''() => {
                      ''' + _IS_VIS_JS + '''
                      return Array.from(document.querySelectorAll('ds-ticket .ticket-wrapper')).filter(isVis).length === 1;
                    }''')
                if ready is _JS_UNSUPPORTED:
                    ready = sum(el.is_visible() for el in frame.query_all('ds-ticket .ticket-wrapper')) == 1
            if ready is True:
                if (self._composite.health_reader is not None and self._composite.health_reader._driver is not frame
                        and not self._rebind_health_reader(frame)):
                    return False, None, None, None
                if amounts is _JS_UNSUPPORTED:
                    balance_minor, _, _ = read_session_balance(self._composite.top_driver.query_all, MONACOBET_BALANCE_SELECTORS)
                else:
                    balance_minor, _, _ = resolve_session_balance(amounts)
                return True, balance_minor, None, _MONACOBET_USER_ICON
            if attempt < 69:
                self._driver.wait_ms(40)
        return False, None, None, None

    def prepare_leg(self, match_url, *args, fixture, **kwargs):
        if (not isinstance(match_url, str) or match_url != _PORTAL
                or not isinstance(fixture, str) or not _MONACOBET_FIXTURE_ID.fullmatch(fixture)
                or self._event_id is not None):
            raise LiveExecutionForbiddenError('Unbound or repeated MonacoBetSK preparation')
        self._event_id = fixture
        self._match_url = match_url
        # Leg boundary for frame diagnostics: a Script 403 noted during the health check
        # must survive until the leg ends, not be wiped by the selection search.
        self._composite.frame_loss = None
        self._composite.frame_diagnostics = []
        kwargs.setdefault('allow_balance_below_stake', False)
        self._composite.preparing = True
        # Without a numeric fixture the highlights fallback never binds, so nothing would prove the frame later.
        self._composite.binding = bool(_MONACOBET_NUMERIC_FIXTURE_ID.fullmatch(fixture))
        try:
            return super().prepare_leg(match_url, *args, **kwargs)
        finally:
            self._composite.preparing = self._composite.binding = False
            frame = self._composite._oopif_driver
            if isinstance(frame, _MonacoFrame):
                frame.release_nodes()

    def _parse_live_match_rows(self) -> list[dict[str, object]]:
        """Read-only structural parser for live DualSoft ``ds-es-match-desk`` / ``ds-odd`` rows."""
        if not self._on_event():
            return []
        rows: list[dict[str, object]] = []
        for row in self.driver.query_all('ds-es-match-desk .es-match-desk--wrapper'):
            if not row.is_visible():
                continue
            odds = []
            for btn in row.query_all('ds-odd button.odd-btn'):
                if not btn.is_visible():
                    continue
                spans = [sp for sp in btn.query_all('span.odd-btn--odd') if sp.is_visible()]
                if len(spans) != 1:
                    continue
                parsed = parse_odds_decimal(spans[0].inner_text())
                if parsed is not None:
                    odds.append(parsed)
            lines = [ln.strip() for ln in (row.inner_text() or '').splitlines() if ln.strip()]
            rows.append({'lines': lines, 'odds': odds})
        return rows

    def _overlay_visible(self, frame=None) -> bool:
        sel = '#CybotCookiebotDialog, [id*="cookie" i], dialog, [role="dialog"], [aria-modal="true"]'
        for driver in (self._composite.top_driver, frame or self._composite.oopif()):
            if driver is None:
                return True
            visible = _eval_page_js(driver, '''sel => {
              ''' + _IS_VIS_JS + '''
              return Array.from(document.querySelectorAll(sel)).some(isVis);
            }''', sel)
            if visible is _JS_UNSUPPORTED:
                visible = any(el.is_visible() for el in driver.query_all(sel))
            if visible is not False:
                return True
        return False

    def _is_betslip_clean_empty(self, frame=None):
        frame = frame or self._composite.oopif()
        if frame is None:
            return False, 'betslip_not_empty'
        clean = _eval_page_js(frame, '''() => {
          ''' + _IS_VIS_JS + '''
          const visible = sel => Array.from(document.querySelectorAll(sel)).filter(isVis);
          const counts = visible('span.ticket-header--matches-nmb');
          return counts.length === 1 && counts[0].innerText.trim() === '0'
            && visible('div.empty-ticket--wrapper').length === 1
            && !visible('ds-ticket-match .ticket-match--wrapper').length;
        }''')
        if clean is not _JS_UNSUPPORTED:
            if clean is not True:
                return False, 'betslip_not_empty'
            ok, reason = self._empty_proof_true(frame)
            return (True, None) if ok else (False, reason)
        counts = [el for el in frame.query_all('span.ticket-header--matches-nmb') if el.is_visible()]
        empties = [el for el in frame.query_all('div.empty-ticket--wrapper') if el.is_visible()]
        legs = [el for el in frame.query_all('ds-ticket-match .ticket-match--wrapper') if el.is_visible()]
        if len(counts) != 1 or (counts[0].inner_text() or '').strip() != '0' or len(empties) != 1 or legs:
            return False, 'betslip_not_empty'
        ok, reason = self._empty_proof_true(frame)
        return (True, None) if ok else (False, reason)

    def _row_teams(self, row) -> tuple[str, str] | None:
        homes = [el for el in row.query_all('.es-match-top--teams.home') if el.is_visible()]
        aways = [el for el in row.query_all('.es-match-top--teams.away') if el.is_visible()]
        if len(homes) != 1 or len(aways) != 1:
            return None
        home = (homes[0].inner_text() or '').strip()
        away = (aways[0].inner_text() or '').strip()
        return (home, away) if home and away else None

    def _slip_teams(self, leg_el) -> tuple[str, str] | None:
        teams = [el for el in leg_el.query_all('.ticket-match-teams--team') if el.is_visible()]
        if len(teams) != 2:
            return None
        away_els = [el for el in leg_el.query_all('.ticket-match-teams--team.away') if el.is_visible()]
        if len(away_els) != 1:
            return None
        home_els = [el for el in teams if 'away' not in (el.get_attribute('class') or '').split()]
        if len(home_els) != 1:
            return None
        home = (home_els[0].inner_text() or '').strip()
        away = (away_els[0].inner_text() or '').strip()
        return (home, away) if home and away else None

    def _detail_header_matches(self, home: str, away: str, *, frame=None) -> bool:
        drv = frame if frame is not None else self.driver
        norm_home = _norm_monaco_label(home)
        norm_away = _norm_monaco_label(away)
        if not norm_home or not norm_away:
            return False
        pair = _eval_page_js(drv, '''() => {
          ''' + _IS_VIS_JS + '''
          const visible = (root, sel) => Array.from(root.querySelectorAll(sel)).filter(isVis);
          let headers = visible(document, 'ds-match-special-header');
          if (!headers.length) headers = Array.from(document.querySelectorAll('ds-match-special-header'))
            .filter(h => h.innerText.trim());
          if (headers.length !== 1) return [];
          const h = visible(headers[0], '.match-special--header-teams-home, .match-special-header--teams.home, .home');
          const a = visible(headers[0], '.match-special--header-teams-away, .match-special-header--teams.away, .away');
          if (!h.length && !a.length) return headers[0].innerText;
          return h.length === 1 && a.length === 1 && h[0] !== a[0] ? [h[0].innerText, a[0].innerText] : [];
        }''')
        if pair is _JS_UNSUPPORTED:
            raw_headers = drv.query_all('ds-match-special-header')
            vis_headers = [el for el in raw_headers if el.is_visible()]
            headers = vis_headers if vis_headers else [el for el in raw_headers if (el.inner_text() or '').strip()]
            if len(headers) != 1:
                return False
            hdr = headers[0]
            h_els = [el for el in hdr.query_all('.match-special--header-teams-home, .match-special-header--teams.home, .home') if el.is_visible()]
            a_els = [el for el in hdr.query_all('.match-special--header-teams-away, .match-special-header--teams.away, .away') if el.is_visible()]
            if h_els or a_els:
                return (len(h_els) == len(a_els) == 1
                        and _norm_monaco_label(h_els[0].inner_text()) == norm_home
                        and _norm_monaco_label(a_els[0].inner_text()) == norm_away)
            pair = hdr.inner_text() or ''
        if not isinstance(pair, str):
            return isinstance(pair, list) and list(map(_norm_monaco_label, pair)) == [norm_home, norm_away]
        lines = [_norm_monaco_label(ln) for ln in pair.splitlines() if _norm_monaco_label(ln)]
        if not lines:
            return False
        pair_matches = []
        for raw_ln in pair.splitlines():
            teams = _split_event_teams(raw_ln.strip())
            if teams is not None:
                pair_matches.append((_norm_monaco_label(teams[0]), _norm_monaco_label(teams[1])))
        if pair_matches:
            return len(pair_matches) == 1 and pair_matches[0] == (norm_home, norm_away)
        try:
            home_idx = lines.index(norm_home)
            away_idx = lines.index(norm_away)
        except ValueError:
            return False
        return home_idx < away_idx

    def _ensure_detail_view(self, frame, fixture: str | None, home: str, away: str) -> bool:
        """Navigate the DualSoft OOPIF directly to ``matchCode=<fixture>`` and wait for detail DOM."""
        if not isinstance(fixture, str) or not _MONACOBET_NUMERIC_FIXTURE_ID.fullmatch(fixture):
            return False
        if not _oopif_has_match_code(_current_url(frame), fixture):
            detail_url = _MONACOBET_DETAIL_URL_TEMPLATE.format(fixture=fixture)
            try:
                nav_resp = frame.goto(detail_url, timeout_ms=10000)
            except Exception:
                return False
            if nav_resp.error_text or (isinstance(nav_resp.status, int) and nav_resp.status >= 400):
                return False
            if self._composite.oopif() is not frame or not _is_dualsoft_origin_url(nav_resp.url):
                return False
        if type(frame).url is _NATIVE_URL:
            if not _wait_for_dom(frame, r'''teams => {
              const norm = s => s.trim().replace(/\s+/g,' ').toLowerCase().normalize('NFKD').replace(/\p{M}/gu,'');
              return Array.from(document.querySelectorAll('ds-match-special-header')).some(h =>
                teams.every(t => norm(h.textContent).includes(t) || norm(h.innerText).includes(t)))
                && !!document.querySelector('ds-match-special ds-bet-group');
            }''', [_norm_monaco_label(home), _norm_monaco_label(away)], 5000):
                return False
            # Target.getTargets is browser-side; avoid waiting for another renderer frame-tree walk.
            return (self._composite.oopif() is frame
                    and _oopif_has_match_code(self._composite._oopif_target_url, fixture)
                    and self._top_account_visible()
                    and self._detail_header_matches(home, away, frame=frame))
        # Non-native drivers have no renderer-side observer.
        for attempt in range(51):
            if not self._on_event() or not self._top_account_visible():
                return False
            if self._composite.oopif() is not frame:
                return False
            if (_oopif_has_match_code(frame.url, fixture) and frame.query_all('ds-match-special ds-bet-group')
                    and self._detail_header_matches(home, away, frame=frame)):
                return True
            if attempt < 50:
                self._driver.wait_ms(100)
        return False

    def _bound_choice(self, frame, scan, spec, expected_tip, home, away):
        coords = _unique_choice(scan, expected_tip, spec, home, away)
        if coords is None:
            return []
        row_idx, btn_idx = coords
        root = frame
        for selector, idx in (('ds-match-special ds-bet-group', scan[0]),
                              ('.odds-row', row_idx), ('ds-odd button.odd-btn', btn_idx)):
            items = root.query_all(selector)
            if idx >= len(items):
                return []
            root = items[idx]
        # Never trust a position across CDP calls, even if a replacement has the same price.
        fresh = _detail_scan(frame, spec, root)
        if not fresh or _unique_choice(fresh, expected_tip, spec, home, away) is None:
            return []
        return [root]

    @_hit_proof_scope
    def _find_detail_selection_button(
        self,
        spec: _MonacoMarketSpec,
        expected_tip: str,
        home: str,
        away: str,
        *,
        frame,
    ):
        # The first hydrated group need not be ours. False = missing; None = ambiguous.
        diag: dict = {}
        scan = _detail_scan(frame, spec)
        remaining = 25
        native = type(frame).url is _NATIVE_URL
        if native and scan is False:
            started = monotonic()
            _wait_for_group(frame, spec, remaining, expanded=False)
            remaining = max(0, remaining - max(1, int((monotonic() - started) / .060)))
            scan = _detail_scan(frame, spec, diag=diag)
        while not native and scan is False and remaining:
            self._driver.wait_ms(60)
            remaining -= 1
            scan = _detail_scan(frame, spec, diag=diag if remaining == 0 else None)
        if scan is None or scan is False:
            if scan is False:
                self._miss = 'market_not_found'
                self._miss_diag = diag or None
                self.r45_diagnostics = dict(miss=self._miss, iframe=self._composite.oopif() is frame,
                    hydration_polls=25-remaining, native=bool(native),
                    counts={k:v for k,v in diag.items() if type(v) is int and k.isidentifier()})
            return []
        if remaining < 25 and (self._composite.oopif() is not frame
                               or not _oopif_has_match_code(_current_url(frame), self._event_id)
                               or not self._detail_header_matches(home, away, frame=frame)):
            return []
        if scan is not _JS_UNSUPPORTED and scan[2]:
            return self._bound_choice(frame, scan, spec, expected_tip, home, away)
        groups = frame.query_all('ds-match-special ds-bet-group')
        if scan is not _JS_UNSUPPORTED:
            groups = groups[scan[0]:scan[0] + 1]
        matching_groups = []
        header_snapshot = None
        for group in groups:
            if scan is not _JS_UNSUPPORTED:
                headers = group.query_all('.match-special-bet-pick-group')
                hdr_idx = scan[1]
                if hdr_idx >= len(headers):
                    return []
                header_snapshot = _evaluate(headers[hdr_idx], '''(h, attrs) => {
                  ''' + _IS_VIS_JS + '''
                  const names = Array.from(h.querySelectorAll('.match-special-bet-pick-group--label')).filter(isVis);
                  if (!h.isConnected || !isVis(h) || names.length !== 1) return null;
                  return [names[0].innerText, h.innerText, Object.fromEntries(attrs.map(k => [k, h.getAttribute(k)]))];
                }''', _CHOICE_ATTRS + ('title',))
                if not header_snapshot or _norm_monaco_label(header_snapshot[0]) not in spec.group_labels:
                    return []
                matching_groups.append((group, headers[hdr_idx]))
                continue
            headers = group.query_all('.match-special-bet-pick-group')
            if len(headers) != 1 or not headers[0].is_visible():
                continue
            header = headers[0]
            labels = [el for el in header.query_all('.match-special-bet-pick-group--label') if el.is_visible()]
            if len(labels) != 1:
                continue
            lbl_norm = _norm_monaco_label(labels[0].inner_text())
            if lbl_norm in spec.group_labels:
                matching_groups.append((group, header))
        if len(matching_groups) != 1:
            return []
        group, header = matching_groups[0]
        attrs = header_snapshot[2] if header_snapshot else None
        hdr_classes = ((attrs['class'] if attrs else header.get_attribute('class')) or '').split()

        def bound_rows(snapshot):
            rows = group.query_all('.odds-row')
            if snapshot is not _JS_UNSUPPORTED:
                rows = [rows[i] for i, _, _ in snapshot[2] if i < len(rows)]
            return [row for row in rows if row.is_visible()]

        visible_rows = bound_rows(scan) if scan is _JS_UNSUPPORTED else []
        if 'selected' not in hdr_classes and not visible_rows:
            if isinstance(header, ActiveCdpElement):
                # Active CDP validates the hit after scrolling; no separate coordinates are needed.
                if self._assert_hit_target_safe(header):
                    self._header_blocked = self._occlusion_meta(selector='.match-special-bet-pick-group')
                    return []
                # Pin the header before the last classification, including changes during scroll.
                if (_detail_scan(frame, spec) != scan or not self._detail_header_matches(home, away, frame=frame)
                        or _evaluate(header, '''(h, [gIdx, hIdx]) => {
                          const group = document.querySelectorAll('ds-match-special ds-bet-group')[gIdx];
                          const headers = group?.querySelectorAll('.match-special-bet-pick-group');
                          return h.isConnected && !!headers && hIdx < headers.length && headers[hIdx] === h && !h.classList.contains('selected');
                        }''', [scan[0], scan[1]]) is not True):
                    return []
            if attrs:
                text, fresh = _evaluate(header, '''(h, attrs) => [
                    h.innerText, Object.fromEntries(attrs.map(k => [k, h.getAttribute(k)]))
                ]''', _CHOICE_ATTRS + ('title',))
                if fresh != attrs or text != header_snapshot[1] or _unsafe_choice(fresh, text):
                    return []
                hdr_text = ' '.join(filter(None, (text, fresh['aria-label'], fresh['title'])))
            else:
                if not header.is_enabled() or _is_monaco_unsafe_control(header):
                    return []
                hdr_text = ' '.join(filter(None, (
                    header.inner_text(), header.get_attribute('aria-label'), header.get_attribute('title'),
                )))
            if (
                _MONACOBET_SUBMIT_LABEL_RE.search(hdr_text)
                or self._overlay_visible(frame)
                or not self._top_account_visible()
                or self._composite.oopif() is not frame
                or not _oopif_has_match_code(_current_url(frame), self._event_id)
            ):
                return []
            try:
                header.click()
            except ElementClickInterceptedError as exc:
                self._header_blocked = self._occlusion_meta(selector='.match-special-bet-pick-group', exc=exc)
                return []
            except BrowserDriverError:
                self._header_blocked = {'reason': 'header_delivery_unverified'}
                return []
        if not visible_rows:
            # Already selected groups may still be mounting. Share the heading wait budget.
            for attempt in range(min(remaining, 1) + 1 if native else remaining + 1):
                if attempt:
                    if native:
                        _wait_for_group(frame, spec, remaining, expanded=True)
                        if (self._composite.oopif() is not frame
                                or not _oopif_has_match_code(_current_url(frame), self._event_id)
                                or not self._detail_header_matches(home, away, frame=frame)):
                            return []
                    else:
                        self._driver.wait_ms(60)
                expanded = _detail_scan(frame, spec)
                if expanded is False:
                    continue
                if (not expanded or (expanded is _JS_UNSUPPORTED) != (scan is _JS_UNSUPPORTED)
                        or (scan is not _JS_UNSUPPORTED and expanded[:2] != scan[:2])):
                    return []
                if expanded is not _JS_UNSUPPORTED and expanded[2]:
                    return self._bound_choice(frame, expanded, spec, expected_tip, home, away)
                visible_rows = bound_rows(expanded)
                if visible_rows:
                    break
        if not visible_rows:
            return []
        is_hcp = spec.family in _MONACOBET_HANDICAP_FAMILIES
        if spec.line is not None:
            matched_rows = []
            for odd_row in visible_rows:
                sv_cols = _visible_special_value_cols(odd_row)
                if len(sv_cols) == 1:
                    row_line = _parse_strict_line(sv_cols[0].inner_text())
                    if row_line is not None and row_line == spec.line:
                        matched_rows.append((odd_row, True))
                elif not sv_cols and is_hcp:
                    vis_btns = [b for b in odd_row.query_all('ds-odd button.odd-btn') if b.is_visible()]
                    row_choices = [(i, True, b.inner_text(), str(self._read_candidate_odds(b) or ''), {})
                                   for i, b in enumerate(vis_btns)]
                    if vis_btns and _inline_handicap_row_matches(row_choices, spec.line):
                        matched_rows.append((odd_row, False))
            if len(matched_rows) != 1:
                return []
            target_rows = matched_rows
        else:
            target_rows = [
                (odd_row, False) for odd_row in visible_rows
                if not _visible_special_value_cols(odd_row)
            ]
            if not target_rows:
                return []
        matched_btns = []
        for odd_row, has_col_line in target_rows:
            for btn in odd_row.query_all('ds-odd button.odd-btn'):
                if not btn.is_visible():
                    continue
                odd_val = self._read_candidate_odds(btn)
                btn_label = _extract_odd_btn_label(btn, odd_val)
                if _choice_label_matches_expected(btn_label, expected_tip, spec, home, away, has_col_line=has_col_line):
                    matched_btns.append(btn)
        if len(matched_btns) != 1:
            return []
        btn = matched_btns[0]
        if not btn.is_enabled() or _is_monaco_unsafe_control(btn) or self._read_candidate_odds(btn) is None:
            return []
        return [btn]

    def _selection_not_found_meta(self):
        lost = self._composite.frame_loss if self._miss == 'oo_frame_invalidated' else None
        notes = list(self._composite.frame_diagnostics)
        diag = self._miss_diag if self._miss == 'market_not_found' and self._miss_diag else {}
        return {**(self._header_blocked or {}), 'miss': self._miss, **diag,
                **({'frame_loss': lost} if lost else {}),
                **({'frame_diagnostics': notes} if notes else {})}

    def _selection_miss_reason(self):
        return self._miss

    def _find_selection_candidates(self, **request):
        self._miss = 'selection_not_found'
        self._miss_diag = None
        frame = self._composite.oopif()
        self.r45_diagnostics = dict(iframe=frame is not None, frame_loss=bool(self._composite.frame_loss))
        found = self._find_in_frame(frame, **request)
        if not found[1] and (frame is None or (isinstance(frame, _MonacoFrame) and frame._invalid)):
            self._miss = 'oo_frame_invalidated'
        return found

    def _find_in_frame(self, frame, *, market, selection, market_id=None, selection_id=None, event_name=None):
        self._header_blocked = None
        self._clear_target()
        if (frame is None or not self._top_account_visible()
                or self._overlay_visible(frame) or not self._is_betslip_clean_empty(frame)[0]):
            return _MONACOBET_HIGHLIGHTS_BTN_SELECTOR, []
        teams = _split_event_teams(event_name)
        if not teams or not isinstance(market, str) or not market.strip() or not isinstance(selection, str) or not selection.strip():
            return _MONACOBET_HIGHLIGHTS_BTN_SELECTOR, []
        if not isinstance(selection_id, str) or not selection_id.strip():
            return _MONACOBET_HIGHLIGHTS_BTN_SELECTOR, []
        home, away = teams
        spec = _resolve_monaco_market_spec(market, market_id)
        if spec is None:
            return _MONACOBET_DETAIL_BTN_SELECTOR, []
        expected_tip = _resolve_monaco_outcome(selection, selection_id, spec, home, away)
        if expected_tip is None:
            return _MONACOBET_DETAIL_BTN_SELECTOR, []

        # Primary path: direct DualSoft matchCode=<fixture> detail panel (multi-market).
        if self._ensure_detail_view(frame, self._event_id, home, away):
            self._composite.bound_frame = frame
            self._composite.header_proof = lambda: self._detail_header_matches(home, away, frame=frame)
            btns = self._find_detail_selection_button(spec, expected_tip, home, away, frame=frame)
            if len(btns) != 1:
                return _MONACOBET_DETAIL_BTN_SELECTOR, []
            self._target = (home, away, market, selection, selection_id, expected_tip)
            self._target_line = spec.line
            self._detail_spec = spec
            self._target_group_labels = spec.group_labels
            self._target_outcome_kind = spec.outcome_kind
            return _MONACOBET_DETAIL_BTN_SELECTOR, btns

        # Fallback path: highlights ds-es-match-desk ONLY for 1X2 when detail panel did not mount.
        if (spec.family not in ('1x2', 'h2h_any')
                or (type(frame).url is _NATIVE_URL and _MONACOBET_NUMERIC_FIXTURE_ID.fullmatch(self._event_id or ''))):
            self._miss = 'match_detail_not_loaded'
            return _MONACOBET_DETAIL_BTN_SELECTOR, []
        if expected_tip == '1':
            col_idx = 0
        elif expected_tip == 'X':
            col_idx = 1
        elif expected_tip == '2':
            col_idx = 2
        else:
            return _MONACOBET_HIGHLIGHTS_BTN_SELECTOR, []
        matched_rows = []
        for row in self.driver.query_all('ds-es-match-desk .es-match-desk--wrapper'):
            if not row.is_visible():
                continue
            rt = self._row_teams(row)
            if rt and _norm_monaco_label(rt[0]) == _norm_monaco_label(home) and _norm_monaco_label(rt[1]) == _norm_monaco_label(away):
                matched_rows.append((row, rt))
        if len(matched_rows) != 1:
            return _MONACOBET_HIGHLIGHTS_BTN_SELECTOR, []
        row, (row_home, row_away) = matched_rows[0]
        odd_rows = [el for el in row.query_all('.odds-row') if el.is_visible()]
        qualifying = []
        for odd_row in odd_rows:
            if odd_row.query_all('ds-special-value-column'):
                continue
            c3 = [el for el in odd_row.query_all('.odd-col.oddColCount3') if el.is_visible()]
            if len(c3) == 3 and all(
                len([b for b in col.query_all('ds-odd button.odd-btn') if b.is_visible()]) == 1
                for col in c3
            ):
                qualifying.append(c3)
        if len(qualifying) != 1:
            return _MONACOBET_HIGHLIGHTS_BTN_SELECTOR, []
        cols = qualifying[0]
        btns = [
            btn for btn in cols[col_idx].query_all('ds-odd button.odd-btn')
            if btn.is_visible() and btn.is_enabled() and not _is_monaco_unsafe_control(btn)
        ]
        if len(btns) != 1 or self._read_candidate_odds(btns[0]) is None:
            return _MONACOBET_HIGHLIGHTS_BTN_SELECTOR, []
        self._target = (row_home, row_away, market, selection, selection_id, expected_tip)
        self._target_line = None
        self._target_group_labels = _MONACOBET_FAMILY_LABELS['1x2']
        self._target_outcome_kind = '1x2'
        return _MONACOBET_HIGHLIGHTS_BTN_SELECTOR, btns

    def _read_candidate_odds(self, el):
        if isinstance(el, ActiveCdpElement):
            price = _evaluate(el, '''e => {
              ''' + _IS_VIS_JS + '''
              const spans = Array.from(e.querySelectorAll('span.odd-btn--odd')).filter(isVis);
              return e.isConnected && spans.length === 1 ? spans[0].innerText : null;
            }''')
            return parse_odds_decimal(price) if price else None
        spans = [sp for sp in el.query_all('span.odd-btn--odd') if sp.is_visible()]
        if len(spans) != 1:
            return None
        return parse_odds_decimal(spans[0].inner_text())

    def _pick_matches_request(self, el, **kwargs):
        if not self._target or not self.check_session_health(record_audit=False).healthy:
            return False
        # The health proof just rebound the owner and checked the same frame at login.
        frame = self._composite._oopif_driver
        if frame is None or self._overlay_visible(frame) or not self._is_betslip_clean_empty(frame)[0]:
            return False
        if isinstance(el, ActiveCdpElement):
            if el._driver is not frame:
                return False
            if self._detail_spec is not None:
                home, away, _, _, _, tip = self._target
                url = frame.bound_url() if isinstance(frame, _MonacoFrame) else _current_url(frame)
                if not (_oopif_has_match_code(url, self._event_id)
                        and self._detail_header_matches(home, away, frame=frame)):
                    return False
                scan = _detail_scan(frame, self._detail_spec, el)
                return bool(scan and _unique_choice(scan, tip, self._detail_spec, home, away,
                    request_ids={'data-event-id': self._event_id, 'data-market-id': kwargs.get('market_id'),
                                 'data-selection-id': self._target[4]}))
        if not el.is_visible() or not el.is_enabled() or _is_monaco_unsafe_control(el):
            return False
        odds = self._read_candidate_odds(el)
        if odds is None:
            return False
        if self._detail_spec is None:
            return True
        home, away, _, _, _, tip = self._target
        if not (_oopif_has_match_code(frame.url, self._event_id)
                and self._detail_header_matches(home, away, frame=frame)
                and _choice_label_matches_expected(_extract_odd_btn_label(el, odds), tip,
                                                   self._detail_spec, home, away, has_col_line=True)):
            return False
        return True

    def _betslip_leg_elements(self):
        # DualSoft has a single leg selector. Never let a preferred wrapper hide a second leg.
        frame = self._composite.read_frame()
        if frame is None:
            return []
        if type(frame).url is not _NATIVE_URL:
            return super()._betslip_leg_elements()
        return [el for el in frame.query_all(self._selectors.betslip_leg[0])
                if _evaluate(el, 'e => {' + _IS_VIS_JS + 'return e.isConnected && isVis(e)}') is True]

    def _read_betslip_leg_info(self, leg_el):
        info = super()._read_betslip_leg_info(leg_el)
        frame = self._composite.read_frame()
        if not self._target or frame is None:
            info['suspended'] = True
            return info
        if isinstance(leg_el, ActiveCdpElement):
            url = frame.bound_url() if isinstance(frame, _MonacoFrame) else _current_url(frame)
            if leg_el._driver is not frame or (self._detail_spec and not _oopif_has_match_code(url, self._event_id)):
                info['suspended'] = True
                return info
            whole, labels, ticket = _evaluate(leg_el, '''leg => {
              ''' + _IS_VIS_JS + '''
              const visible = (root, sel) => Array.from(root.querySelectorAll(sel)).filter(isVis);
              const counts = visible(document, 'span.ticket-header--matches-nmb');
              const legs = visible(document, 'ds-ticket-match .ticket-match--wrapper');
              const teams = visible(leg, '.ticket-match-teams--team');
              const away = teams.filter(t => t.classList.contains('away'));
              const tips = visible(leg, '.ticket-match-tip');
              const labels = teams.length === 2 && away.length === 1 && tips.length === 1
                ? [teams.find(t => t !== away[0]), away[0], tips[0]].map(e => e.innerText.trim()) : null;
              const whole = !!labels && leg.isConnected && legs.length === 1 && legs[0] === leg &&
                  counts.length === 1 && counts[0].innerText.trim() === '1' &&
                  !visible(leg, '.suspended, [data-suspended="true"], .tip-error, .error').length;
              return [whole, labels, leg.closest('ds-ticket-match')?.id ?? null];
            }''')
            st, tip_text = (labels[:2], labels[2]) if labels else (None, None)
            if not whole:
                info['suspended'] = True
                self._set_tip(info, st, tip_text, ticket)
                return info
        else:
            ticket = None
            counts = [el for el in frame.query_all('span.ticket-header--matches-nmb') if el.is_visible()]
            st = self._slip_teams(leg_el)
            tip_els = [el for el in leg_el.query_all('.ticket-match-tip') if el.is_visible()]
            susp_els = leg_el.query_all('.suspended, [data-suspended="true"], .tip-error, .error')
            if (len(counts) != 1 or (counts[0].inner_text() or '').strip() != '1'
                    or not st or len(tip_els) != 1 or any(el.is_visible() for el in susp_els)):
                info['suspended'] = True
                self._set_tip(info, st, tip_els[0].inner_text() if len(tip_els) == 1 else None)
                return info
            tip_text = tip_els[0].inner_text()
        _home, _away, market, selection, selection_id, _tip = self._target
        market_label, tip_token, line_val, odd_val = self._set_tip(info, st, tip_text, ticket)
        info['live_odds'] = odd_val
        info['match_text'] = f'{st[0]} - {st[1]}'
        info['market_text'] = market_label or ''
        info['selection_text'] = tip_token or ''
        info['line'] = line_val
        if not info['own_row'] or odd_val is None:
            info['suspended'] = True
            return info
        info['selection_id'] = selection_id
        info['market_text'] = market
        info['selection_text'] = selection
        return info

    def _set_tip(self, info, teams, tip_text, ticket=None):
        """Key of the row and whether it names our target. A suspended row still has to prove both."""
        market_label, tip_token, line_val, odd_val = parsed = _parse_monaco_tip_detail(tip_text)
        if not teams or not tip_token:
            info['own_row'] = False
            return parsed
        # Used only within the attempt that clicked. The labels are the same in a rematch, so a row
        # whose parent lost or changed its "<number>-ticket" ID is no longer the one we marked.
        if re.fullmatch(r'[0-9]+-ticket', ticket or ''):
            info['slip_key'] = [ticket, *teams, market_label, tip_token, None if line_val is None else str(line_val)]
        row_home, row_away, market, _selection, _selection_id, expected_tip = self._target
        outcome_kind = self._target_outcome_kind or '1x2'
        is_hcp = bool(self._detail_spec and self._detail_spec.family in _MONACOBET_HANDICAP_FAMILIES)
        hc_side = _MONACOBET_HC_SIDE_RE.fullmatch(_norm_monaco_label(tip_token)) if is_hcp else None
        canonical_line = line_val
        if hc_side is not None and self._target_line is not None:
            # DualSoft betslip renders "HC 1 {+hcp}" (home) or "HC 2 {-hcp}" (away) with away sign negated.
            side = hc_side.group(1)
            tip_ok = side == expected_tip
            line_ok = line_val is not None and line_val == _expected_handicap_side_line(self._target_line, side)
            if side == '2' and line_val is not None:
                canonical_line = -line_val
        else:
            tip_ok = _tip_token_matches_expected(tip_token, expected_tip, outcome_kind, row_home, row_away)
            line_ok = line_val == self._target_line
        teams_ok = (_norm_monaco_label(teams[0]) == _norm_monaco_label(row_home)
                    and _norm_monaco_label(teams[1]) == _norm_monaco_label(row_away))
        mkt_norm = _norm_monaco_label(market_label)
        target_mkt_norm = _norm_monaco_label(market)
        mkt_ok = bool(mkt_norm) and (
            mkt_norm == target_mkt_norm
            or mkt_norm in self._target_group_labels
            or (mkt_norm in _MONACOBET_FAMILY_LABELS['1x2'] and target_mkt_norm in _MONACOBET_FAMILY_LABELS['1x2'])
        )
        info['own_row'] = teams_ok and tip_ok and mkt_ok and line_ok
        return market_label, tip_token, canonical_line, odd_val

    def _is_requested_leg(self, info, **request):
        return info.get('own_row') is True

    def _leg_labels_match(self, leg_info, *, market, selection, event_name):
        if not self._target:
            return False
        teams = _split_event_teams(event_name)
        slip_teams = _split_event_teams(leg_info.get('match_text'))
        if not teams or not slip_teams:
            return False
        if _norm_monaco_label(teams[0]) != _norm_monaco_label(slip_teams[0]) or _norm_monaco_label(teams[1]) != _norm_monaco_label(slip_teams[1]):
            return False
        if self._target_line is not None or leg_info.get('line') is not None:
            if leg_info.get('line') != self._target_line:
                return False
        return (
            _norm_ci(leg_info.get('market_text')) == _norm_ci(market)
            and _norm_ci(leg_info.get('selection_text')) == _norm_ci(selection)
        )

    def _verify_betslip_leg_matches(self, leg_info, *, selection, selection_id):
        return bool(
            self._target
            and not leg_info.get('suspended')
            and leg_info.get('selection_id') == selection_id
            and self._target[3:5] == (selection, selection_id)
        )

    def _locate_stake_input(self):
        frame = self._composite.read_frame()
        if frame is None:
            return None, None, 'stake_input_not_found'
        if type(frame).url is _NATIVE_URL:
            selector, = self._selectors.betslip_stake_input
            fields = frame.query_all(selector)
            if not fields:
                return selector, None, 'stake_input_not_found'
            if len(fields) != 1:
                return selector, None, f'stake_input_ambiguous:{len(fields)}'
            field = fields[0]
            alternatives, names = self._stake_field_attr_spec(selector)
            snap = _evaluate(field, '''(field, [sel, names]) => {
              ''' + _IS_VIS_JS + '''
              if (!field.isConnected || !field.matches(sel) || !field.closest('ds-ticket') ||
                  !isVis(field) || document.querySelectorAll(sel).length !== 1 ||
                  field.matches(':disabled, [aria-disabled="true" i]')) return null;
              return (''' + _CDP_STAKE_FIELD_SNAPSHOT_JS + ''').call(field, names);
            }''', [selector, names + ['aria-disabled']])
            url = frame.bound_url() if isinstance(frame, _MonacoFrame) else _current_url(frame)
            if (not self._stake_field_snapshot_matches(snap, alternatives)
                    or (snap['attrs']['aria-disabled'] or '').strip().lower() == 'true'
                    or (self._detail_spec and not _oopif_has_match_code(url, self._event_id))):
                return selector, None, 'unsafe_stake_input'
            return selector, field, None
        selector, field, error = super()._locate_stake_input()
        if field and (
            not self._on_event()
            or field.get_attribute('readonly') is not None
            or (field.get_attribute('type') or 'text').lower() not in ('text', 'number', 'tel')
        ):
            return selector, None, 'unsafe_stake_input'
        return selector, field, error

    def _locate_submit_button(self):
        frame = self._composite.read_frame()
        if not isinstance(frame, _MonacoFrame):
            return super()._locate_submit_button()
        selector, = self._selectors.submit_button
        buttons = frame.query_all(selector)
        if not buttons:
            return selector, None, 'submit_button_not_found'
        if len(buttons) != 1:
            return selector, None, f'submit_button_ambiguous:{len(buttons)}'
        button = buttons[0]
        if _evaluate(button, '''(b, sel) => {
          ''' + _IS_VIS_JS + '''
          return b.isConnected && b.matches(sel) && !!b.closest('ds-ticket') && isVis(b)
            && document.querySelectorAll(sel).length === 1 && !b.matches(':disabled, [disabled]')
            && (b.getAttribute('aria-disabled') || '').trim().toLowerCase() !== 'true';
        }''', selector) is not True:
            return selector, button, 'submit_button_disabled'
        return selector, button, None

    def _read_betslip_payout_once(self):
        frame = self._composite.read_frame()
        if frame is None:
            return None
        text = _eval_page_js(frame, '''() => {
          ''' + _IS_VIS_JS + '''
          const payouts = Array.from(document.querySelectorAll('.ticket-details-max-win')).filter(isVis);
          return payouts.length === 1 ? payouts[0].innerText : null;
        }''')
        if text is not _JS_UNSUPPORTED:
            return parse_eur_cents(text) if text else None
        payout = super()._read_betslip_payout_cents()
        if payout is not None:
            return payout
        matches = []
        for el in self.driver.query_all('.ticket-details-max-win'):
            if not el.is_visible():
                continue
            parsed = parse_eur_cents(el.inner_text() or '')
            if parsed is not None:
                matches.append(parsed)
        return matches[0] if len(matches) == 1 else None

    def _read_betslip_payout_cents(self):
        blurred = False
        before_payout = None
        stake_sel, stake_el, stake_err = self._locate_stake_input()
        if isinstance(stake_el, ActiveCdpElement):
            # One bound read across blur. Never carry the snapshot into the final slip proof.
            snap = _evaluate(stake_el, '''(e, sel) => {
              ''' + _IS_VIS_JS + '''
              if (!e.isConnected || !e.matches(sel) || !isVis(e) ||
                  document.querySelectorAll(sel).length !== 1) return null;
              const payout = () => {
                const p = Array.from(document.querySelectorAll('.ticket-details-max-win')).filter(isVis);
                return p.length === 1 ? p[0].innerText : null;
              };
              const focused = document.activeElement === e;
              const before = focused ? payout() : null;
              if (focused) e.blur();
              return [focused, before, payout()];
            }''', stake_sel)
            if not snap:
                return None
            blurred, before, after = snap
            before_payout = parse_eur_cents(before) if before else None
            payout = parse_eur_cents(after) if after else None
        else:
            if stake_err and self._composite.bound_frame is not None and type(self._composite.bound_frame).url is _NATIVE_URL:
                return None
            if stake_el is not None and stake_err is None:
                before_payout = self._read_betslip_payout_once()
                if _evaluate(stake_el, 'e => { if (document.activeElement === e) { e.blur(); return true; } return false; }') is True:
                    blurred = True
            payout = self._read_betslip_payout_once()
        if not blurred:
            return payout
        if payout is not None and (before_payout is None or payout != before_payout):
            return payout
        waited_ms = 0
        if isinstance(stake_el, ActiveCdpElement) and type(stake_el._driver).url is _NATIVE_URL:
            # Wake at recalculation, retaining the old 240 ms unchanged / 400 ms missing deadlines.
            delay = 240 if payout is not None else 400
            started = monotonic()
            _wait_for_dom(stake_el._driver, '''previous => {
              ''' + _IS_VIS_JS + '''
              const p = Array.from(document.querySelectorAll('.ticket-details-max-win')).filter(isVis);
              return p.length === 1 && p[0].innerText !== previous;
            }''', after, delay)
            waited_ms = min(delay, int((monotonic() - started) * 1000))
            payout = self._read_betslip_payout_once()
            if payout is not None and (payout != before_payout or waited_ms >= 240):
                return payout
        while waited_ms < 400:
            step_ms = min(40, 400 - waited_ms)
            self._driver.wait_ms(step_ms)
            waited_ms += step_ms
            payout = self._read_betslip_payout_once()
            if payout is not None and (before_payout is None or payout != before_payout):
                return payout
            if before_payout is not None and payout == before_payout and waited_ms >= 240:
                return payout
        return payout

    @_hit_proof_scope
    def clear_betslip(self, audit=None, **kwargs):
        del audit, kwargs
        if self._is_betslip_clean_empty()[0]:
            return True
        frame = self._composite.oopif()
        if frame is None:
            return False
        if type(frame).url is _NATIVE_URL:
            if not self._target or self._overlay_visible(frame) or not self.check_session_health(record_audit=False).healthy:
                return False
            legs = self._betslip_leg_elements()
            if len(legs) != 1:
                return False
            market, selection, selection_id = self._target[2:5]
            identity = self._leg_identity(legs[0], self._read_betslip_leg_info(legs[0]), market=market,
                                          selection=selection, selection_id=selection_id, market_id=None)
            if not identity:
                return False
        close_btns = [
            el for el in self.driver.query_all('ds-ticket-match .ticket-match--wrapper div.ticket-match-close-btn')
            if el.is_visible()
        ]
        target = close_btns[0] if len(close_btns) == 1 else None
        if target is None and not close_btns:
            hdr_btns = [
                el for el in self.driver.query_all('ds-ticket button.ticket-header--button')
                if el.is_visible()
                and el.is_enabled()
                and any(ic.is_visible() for ic in el.query_all('.icon-delete'))
            ]
            if len(hdr_btns) == 1:
                target = hdr_btns[0]
        if target is not None and type(frame).url is _NATIVE_URL:
            xy, error = self._prepare_click_target(target)
            if (error or not xy or self._composite.oopif() is not frame or self._overlay_visible(frame)
                    or len(self._betslip_leg_elements()) != 1
                    or not self._same_leg(legs[0], self._read_betslip_leg_info(legs[0]), identity)):
                return False
            if _evaluate(target, '''(el, local) => {
              ''' + _IS_VIS_JS + '''
              const visible = sel => Array.from(document.querySelectorAll(sel)).filter(isVis);
              const removes = visible('ds-ticket-match .ticket-match--wrapper div.ticket-match-close-btn');
              if (local) return removes.length === 1 && removes[0] === el && isVis(el.closest('.ticket-match--wrapper'));
              const buttons = visible('ds-ticket button.ticket-header--button');
              return !removes.length && buttons.length === 1 && buttons[0] === el &&
                     Array.from(el.querySelectorAll('.icon-delete')).some(isVis);
            }''', bool(close_btns)) is not True:
                return False
        if (target is None or not target.is_enabled() or _is_monaco_unsafe_control(target)
                or _MONACOBET_SUBMIT_LABEL_RE.search(' '.join(filter(None, (
                    target.inner_text(), target.get_attribute('aria-label'), target.get_attribute('title'),
                )))) or self._composite.oopif() is not frame):
            return False
        target.click()
        for attempt in range(68):
            if attempt:
                self._driver.wait_ms(60)
            if self._is_betslip_clean_empty()[0]:
                return True
        return False

    def submit_leg(self, prepared_leg=None, *, dry_run=True, **kwargs):
        if (dry_run is not False or getattr(self, '_submit_trace', None) is None
                or self._last_owned_prepared is not prepared_leg):
            raise LiveExecutionForbiddenError('Supervised broker required')
        return super().submit_leg(prepared_leg, dry_run=False, **kwargs)

    def cancel_leg_online(self, *args, **kwargs):
        raise LiveExecutionForbiddenError('MonacoBetSK preparation only')
