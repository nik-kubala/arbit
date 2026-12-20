"""MonacoBet PREMATCH: provisional offline Playwright selectors, never live execution.

The portal URL identifies no event. Bind the native triple and the displayed
proposition in the one DualSoft frame, then verify both again on the slip.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

from ..journal import LiveExecutionForbiddenError
from ..readers.models import parse_countdown_seconds, parse_eur_cents, parse_odds_decimal
from ..readers.selectors import MONACOBET_ALLOWED_FRAME_ORIGINS, UNSAFE_ACTION_SELECTORS
from ..readers.waf import detect_access_gate
from ..state_machine import assert_offline_only
from ..storno import evaluate_storno_window
from .base import (
    ActiveSelectorMap, AnomalyCode, BaseBrowserExecutionAdapter, SessionHealthResult,
    SessionHealthStatus, StornoResult, StornoStatus, _clean_ticket_id, _is_unsafe_control,
    _norm_ci, _resolve_expected_refund_cents,
)
from .driver import ActiveCdpPageDriver, BrowserDriverError, NavigationResponse, PlaywrightElement, PlaywrightPageDriver
from .tipos import _evaluate, _extract_strict_eur_cents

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


_MONACOBET_ALLOWED_ORIGIN = MONACOBET_ALLOWED_FRAME_ORIGINS[0]
_MONACOBET_PLAYER_TOGGLE = 'a.shf-button[data-test-role="menu__toggle menu__toggle--player"]'
_MONACOBET_USER_ICON = 'a.shf-button[data-test-role="menu__toggle menu__toggle--player"] .monacobet-icon--user'
_MONACOBET_FIXTURE_ID = re.compile(r'[A-Za-z0-9_.:-]{1,128}')
_MONACOBET_SUBMIT_LABEL_RE = re.compile(r'poda|vsad|stavi|submit|place|accept|prija|potvrd|confirm', re.I)
_MONACOBET_1X2_MARKETS = frozenset({
    'výsledok zápasu', 'vysledok zapasu', '1x2', 'zápas', 'zapas', 'winner',
})
_MONACOBET_1X2_PREFIXES = ('552:', '562:', '563:', '558:')
_MONACOBET_DRAW_TOKENS = frozenset({'x', '0', 'remíza', 'remiza', 'draw'})

MONACOBET_DRY_RUN_SELECTORS = ActiveSelectorMap(
    bookmaker='MonacoBetSK',
    dom_source='Live R27b DualSoft OOPIF betslip DOM (kurzy.monacobet.sk + ibet-monaco.dualsoft.bet)',
    logged_in_indicators=(_MONACOBET_USER_ICON,),
    guest_text_markers=('Prihlásiť sa', 'Prihlásiť'),
    selection_candidates=('ds-es-match-desk ds-odd button.odd-btn',),
    betslip_wrapper=('ds-ticket .ticket-wrapper', 'ds-ticket'),
    betslip_leg=('ds-ticket-match .ticket-match--wrapper',),
    betslip_match=('.ticket-match-teams',),
    betslip_selection=('.ticket-match-tip',),
    betslip_odds=('.ticket-match-tip', 'ds-ticket-odd'),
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


def _parse_monaco_tip_parts(raw: str | None) -> tuple[str | None, str | None, object]:
    """Parse DualSoft ``.ticket-match-tip`` text into (market_label, tip_token, odd_decimal)."""
    if not isinstance(raw, str):
        return None, None, None
    tokens = [tok.strip() for ln in raw.splitlines() for tok in ln.split('•') if tok.strip()]
    if not tokens:
        return None, None, None
    odd_val = parse_odds_decimal(tokens[-1])
    if odd_val is not None:
        tokens = tokens[:-1]
    if len(tokens) == 2:
        return tokens[0], tokens[1], odd_val
    if len(tokens) == 1:
        return None, tokens[0], odd_val
    return None, None, odd_val


def _is_dualsoft_origin_url(url: str) -> bool:
    if not isinstance(url, str) or not url:
        return False
    parsed = urlsplit(url)
    allowed = urlsplit(_MONACOBET_ALLOWED_ORIGIN)
    return parsed.scheme == allowed.scheme and parsed.netloc == allowed.netloc


class _MonacoCdpCompositeDriver:
    """Keep navigation/screenshots on the portal; attach DOM queries to the single DualSoft OOPIF."""

    def __init__(self, top_driver: ActiveCdpPageDriver) -> None:
        self._top = top_driver
        self._oopif_target_id: str | None = None
        self._oopif_session_id: str | None = None
        self._oopif_driver: ActiveCdpPageDriver | None = None

    @property
    def top_driver(self) -> ActiveCdpPageDriver:
        return self._top

    @property
    def url(self) -> str:
        return self._top.url

    def title(self) -> str:
        return self._top.title()

    def top_query_all(self, selector: str):
        return self._top.query_all(selector)

    def detach_oopif(self) -> None:
        sid = self._oopif_session_id
        self._oopif_target_id = None
        self._oopif_session_id = None
        self._oopif_driver = None
        if sid:
            try:
                self._top._client.send('Target.detachFromTarget', {'sessionId': sid})
            except Exception:
                pass

    def oopif(self) -> ActiveCdpPageDriver | None:
        if self._top.url != _PORTAL:
            self.detach_oopif()
            return None
        iframes = [el for el in self._top.query_all('iframe#dynamicIframe') if el.is_visible()]
        if len(iframes) != 1:
            self.detach_oopif()
            return None
        try:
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
        if self._oopif_target_id == target_id and self._oopif_driver is not None:
            self._oopif_driver._url = target_url
            return self._oopif_driver
        self.detach_oopif()
        try:
            attached = self._top._client.send(
                'Target.attachToTarget',
                {'targetId': target_id, 'flatten': True},
            )
            session_id = attached.get('sessionId')
            if not isinstance(session_id, str) or not session_id:
                return None
            try:
                oopif_driver = ActiveCdpPageDriver(
                    self._top._client,
                    session_id=session_id,
                    url=target_url,
                )
            except Exception:
                try:
                    self._top._client.send('Target.detachFromTarget', {'sessionId': session_id})
                except Exception:
                    pass
                return None
        except BrowserDriverError:
            return None
        self._oopif_target_id = target_id
        self._oopif_session_id = session_id
        self._oopif_driver = oopif_driver
        return oopif_driver

    def goto(self, url: str, *, timeout_ms: int = 20000) -> NavigationResponse:
        self.detach_oopif()
        return self._top.goto(url, timeout_ms=timeout_ms)

    def park_blank(self, *, timeout_ms: int = 5000) -> str:
        self.detach_oopif()
        return self._top.park_blank(timeout_ms=timeout_ms)

    def query_all(self, selector: str):
        frame = self.oopif()
        return frame.query_all(selector) if frame is not None else []

    def outer_html(self, selector: str | None = None) -> str:
        frame = self.oopif()
        return frame.outer_html(selector) if frame is not None else self._top.outer_html(selector)

    def screenshot(self, *, full_page: bool = False) -> bytes:
        return self._top.screenshot(full_page=full_page)

    def wait_ms(self, ms: int) -> None:
        self._top.wait_ms(ms)

    def readonly_page_view(self):
        frame = self.oopif()
        return frame.readonly_page_view() if frame is not None else self._top.readonly_page_view()


MONACOBET_BALANCE_SELECTORS = (
    'a.shf-button[data-test-role="menu__toggle menu__toggle--player"] [class*="balance" i]',
    'a.shf-button[data-test-role="menu__toggle menu__toggle--player"] [class*="money" i]',
    'header [data-test-role~="player-account__balance--money"]',
    'a.shf-button[data-test-role="menu__toggle menu__toggle--player"]',
)


class MonacoBetDryRunAdapter(BaseBrowserExecutionAdapter):
    """Preparation-only CDP OOPIF adapter for MonacoBetSK DualSoft. Never submit or cancel."""

    BOOKMAKER = 'MonacoBetSK'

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
        self._suppress_audit_io = False

    def detach_oopif(self) -> None:
        self._composite.detach_oopif()

    def _safe_screenshot(self):
        if self._suppress_audit_io:
            return None
        return super()._safe_screenshot()

    def _capture_dom_html(self, selectors=()):
        if self._suppress_audit_io:
            return None
        auth_selectors = {
            _MONACOBET_PLAYER_TOGGLE,
            _MONACOBET_USER_ICON,
            'header',
            *self._selectors.logged_in_indicators,
            *self._selectors.logged_out_indicators,
        }
        if selectors and any(sel in auth_selectors for sel in selectors):
            ordered = []
            for sel in (_MONACOBET_USER_ICON, _MONACOBET_PLAYER_TOGGLE, 'header', *selectors):
                if sel and sel not in ordered:
                    ordered.append(sel)
            for sel in ordered:
                try:
                    html = self._composite.top_driver.outer_html(sel)
                except Exception:
                    continue
                if html:
                    from ..audit import sanitize_dom_html
                    sanitized, _truncated = sanitize_dom_html(html)
                    if not sanitized:
                        return None
                    # Never persist plain balance figures or usernames inside top-frame auth HTML.
                    return re.sub(r">([^<]*\S[^<]*)<", ">[redacted]<", sanitized)
            return None
        return super()._capture_dom_html(selectors)

    def _on_event(self) -> bool:
        return self._composite.url == _PORTAL

    def _top_account_visible(self) -> bool:
        # Check presence/visibility/enabled only; NEVER read or emit balance/PII text.
        if not self._on_event():
            return False
        toggles = self._composite.top_query_all(_MONACOBET_PLAYER_TOGGLE)
        if len(toggles) != 1 or not toggles[0].is_visible() or not toggles[0].is_enabled():
            return False
        icons = self._composite.top_query_all(_MONACOBET_USER_ICON)
        return len(icons) == 1 and icons[0].is_visible()

    def check_session_health(self, **kwargs):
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
        elif not self._on_event():
            reason = 'unexpected_portal_url'
        else:
            top_view = self._composite.top_driver.readonly_page_view()
            top_gate = detect_access_gate(top_view, self.bookmaker)
            if top_gate.blocked or top_gate.signals.has_login_input:
                reason = top_gate.kind.value if top_gate.blocked else 'login_input'
            elif any(el.is_visible() for el in self._composite.top_query_all(','.join(self.selectors.two_fa_selectors))):
                reason = 'two_factor_challenge'
            elif self._composite.oopif() is None:
                if isinstance(status, int) and not isinstance(status, bool) and status in (401, 403, 407, 429):
                    return super().check_session_health(**kwargs)
                reason = 'unexpected_frame_chain'
        if not reason:
            return super().check_session_health(**kwargs)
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

    def _read_logged_in_and_balance(self):
        # Poll briefly while top-frame player toggle and DualSoft OOPIF block wrapper hydrate after cold goto.
        for attempt in range(70):
            if (self._top_account_visible() and self._composite.oopif() is not None
                    and len([el for el in self.driver.query_all('ds-ticket .ticket-wrapper') if el.is_visible()]) == 1):
                balance_minor = None
                for sel in MONACOBET_BALANCE_SELECTORS:
                    try:
                        els = self._composite.top_query_all(sel)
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
        kwargs['clear_betslip_if_non_empty'] = False
        kwargs.setdefault('allow_balance_below_stake', False)
        return super().prepare_leg(match_url, *args, **kwargs)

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

    def _overlay_visible(self) -> bool:
        sel = '#CybotCookiebotDialog, [id*="cookie" i], dialog, [role="dialog"], [aria-modal="true"]'
        return (
            any(el.is_visible() for el in self._composite.top_query_all(sel))
            or any(el.is_visible() for el in self.driver.query_all(sel))
        )

    def _is_betslip_clean_empty(self):
        counts = [el for el in self.driver.query_all('span.ticket-header--matches-nmb') if el.is_visible()]
        empties = [el for el in self.driver.query_all('div.empty-ticket--wrapper') if el.is_visible()]
        legs = [el for el in self.driver.query_all('ds-ticket-match .ticket-match--wrapper') if el.is_visible()]
        if len(counts) != 1 or (counts[0].inner_text() or '').strip() != '0' or len(empties) != 1 or legs:
            return False, 'betslip_not_empty'
        return True, None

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

    def _find_selection_candidates(self, *, market, selection, market_id=None, selection_id=None, event_name=None):
        self._target = None
        if (not self._on_event() or not self._top_account_visible() or self._composite.oopif() is None
                or self._overlay_visible() or not self._is_betslip_clean_empty()[0]):
            return 'ds-es-match-desk ds-odd button.odd-btn', []
        teams = _split_event_teams(event_name)
        if not teams or not isinstance(market, str) or not market.strip() or not isinstance(selection, str) or not selection.strip():
            return 'ds-es-match-desk ds-odd button.odd-btn', []
        if not isinstance(selection_id, str) or not selection_id.strip():
            return 'ds-es-match-desk ds-odd button.odd-btn', []
        mkt_norm = _norm_ci(market)
        mid_str = str(market_id or '').strip()
        if mkt_norm not in _MONACOBET_1X2_MARKETS and not mid_str.startswith(_MONACOBET_1X2_PREFIXES):
            return 'ds-es-match-desk ds-odd button.odd-btn', []
        home, away = teams
        sel_norm = _norm_ci(selection)
        if sel_norm in ('1', _norm_ci(home)):
            col_idx, tip_token = 0, '1'
        elif sel_norm in _MONACOBET_DRAW_TOKENS:
            col_idx, tip_token = 1, 'X'
        elif sel_norm in ('2', _norm_ci(away)):
            col_idx, tip_token = 2, '2'
        else:
            return 'ds-es-match-desk ds-odd button.odd-btn', []
        matched_rows = []
        for row in self.driver.query_all('ds-es-match-desk .es-match-desk--wrapper'):
            if not row.is_visible():
                continue
            rt = self._row_teams(row)
            if rt and _norm_ci(rt[0]) == _norm_ci(home) and _norm_ci(rt[1]) == _norm_ci(away):
                matched_rows.append((row, rt))
        if len(matched_rows) != 1:
            return 'ds-es-match-desk ds-odd button.odd-btn', []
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
            return 'ds-es-match-desk ds-odd button.odd-btn', []
        cols = qualifying[0]
        btns = [
            btn for btn in cols[col_idx].query_all('ds-odd button.odd-btn')
            if btn.is_visible() and btn.is_enabled() and not _is_unsafe_control(btn)
        ]
        if len(btns) != 1 or self._read_candidate_odds(btns[0]) is None:
            return 'ds-es-match-desk ds-odd button.odd-btn', []
        self._target = (row_home, row_away, market, selection, selection_id, tip_token)
        return 'ds-es-match-desk ds-odd button.odd-btn', btns

    def _read_candidate_odds(self, el):
        spans = [sp for sp in el.query_all('span.odd-btn--odd') if sp.is_visible()]
        if len(spans) != 1:
            return None
        return parse_odds_decimal(spans[0].inner_text())

    def _pick_matches_request(self, el, **kwargs):
        del kwargs
        return bool(
            self._target
            and self._on_event()
            and self._top_account_visible()
            and self._composite.oopif() is not None
            and not self._overlay_visible()
            and el.is_visible()
            and el.is_enabled()
            and not _is_unsafe_control(el)
            and self._is_betslip_clean_empty()[0]
            and self._read_candidate_odds(el) is not None
            and self.check_session_health(record_audit=False).healthy
        )

    def _read_betslip_leg_info(self, leg_el):
        info = super()._read_betslip_leg_info(leg_el)
        if not self._target or not self._on_event() or self._composite.oopif() is None:
            info['suspended'] = True
            return info
        counts = [el for el in self.driver.query_all('span.ticket-header--matches-nmb') if el.is_visible()]
        if len(counts) != 1 or (counts[0].inner_text() or '').strip() != '1':
            info['suspended'] = True
            return info
        st = self._slip_teams(leg_el)
        tip_els = [el for el in leg_el.query_all('.ticket-match-tip') if el.is_visible()]
        if not st or len(tip_els) != 1:
            info['suspended'] = True
            return info
        row_home, row_away, market, selection, selection_id, expected_tip = self._target
        market_label, tip_token, odd_val = _parse_monaco_tip_parts(tip_els[0].inner_text())
        info['live_odds'] = odd_val
        info['match_text'] = f'{st[0]} - {st[1]}'
        info['market_text'] = market_label or ''
        info['selection_text'] = tip_token or ''
        tip_ok = tip_token is not None and _norm_ci(tip_token) == _norm_ci(expected_tip)
        teams_ok = _norm_ci(st[0]) == _norm_ci(row_home) and _norm_ci(st[1]) == _norm_ci(row_away)
        mkt_ok = market_label is not None and (
            _norm_ci(market_label) == _norm_ci(market)
            or (_norm_ci(market_label) in _MONACOBET_1X2_MARKETS and _norm_ci(market) in _MONACOBET_1X2_MARKETS)
        )
        susp_els = leg_el.query_all('.suspended, [data-suspended="true"], .tip-error, .error')
        if not teams_ok or not tip_ok or not mkt_ok or odd_val is None or any(el.is_visible() for el in susp_els):
            info['suspended'] = True
            return info
        info['selection_id'] = selection_id
        info['market_text'] = market
        info['selection_text'] = selection
        return info

    def _leg_labels_match(self, leg_info, *, market, selection, event_name):
        if not self._target:
            return False
        teams = _split_event_teams(event_name)
        slip_teams = _split_event_teams(leg_info.get('match_text'))
        if not teams or not slip_teams:
            return False
        if _norm_ci(teams[0]) != _norm_ci(slip_teams[0]) or _norm_ci(teams[1]) != _norm_ci(slip_teams[1]):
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
        selector, field, error = super()._locate_stake_input()
        if field and (
            not self._on_event()
            or field.get_attribute('readonly') is not None
            or (field.get_attribute('type') or 'text').lower() not in ('text', 'number', 'tel')
        ):
            return selector, None, 'unsafe_stake_input'
        return selector, field, error

    def _read_betslip_payout_once(self):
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

    def clear_betslip(self, audit=None, **kwargs):
        del audit, kwargs
        if self._is_betslip_clean_empty()[0]:
            return True
        if not self._on_event() or self._composite.oopif() is None:
            return False
        close_btns = [
            el for el in self.driver.query_all('ds-ticket-match .ticket-match--wrapper div.ticket-match-close-btn')
            if el.is_visible() and not _is_unsafe_control(el)
        ]
        target = close_btns[0] if len(close_btns) == 1 else None
        if target is None and not close_btns:
            hdr_btns = [
                el for el in self.driver.query_all('ds-ticket button.ticket-header--button')
                if el.is_visible()
                and el.is_enabled()
                and not _is_unsafe_control(el)
                and any(ic.is_visible() for ic in el.query_all('.icon-delete'))
                and not _MONACOBET_SUBMIT_LABEL_RE.search(
                    ' '.join(filter(None, (el.inner_text(), el.get_attribute('aria-label'), el.get_attribute('title'))))
                )
            ]
            if len(hdr_btns) == 1:
                target = hdr_btns[0]
        if target is None:
            return False
        target.click()
        for _ in range(67):
            self._driver.wait_ms(60)
            if self._is_betslip_clean_empty()[0]:
                return True
        return False

    def submit_leg(self, *args, **kwargs):
        raise LiveExecutionForbiddenError('MonacoBetSK preparation only')

    def cancel_leg_online(self, *args, **kwargs):
        raise LiveExecutionForbiddenError('MonacoBetSK preparation only')
