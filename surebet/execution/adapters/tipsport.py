"""Tipsport SK single, offline Phase B. No production registration.

execution/storno.py: conditional online cancellation, at least 30 s if activated,
not a fixed deadline. Never infer activation from elapsed time or a receipt.
Authenticated controls are provisional; only the guest offer/row has R18 evidence.
"""
import json
import math
import os
import re
from decimal import Decimal

from ..adapter import CancelTicketRequest
from ..journal import LiveExecutionForbiddenError
from ..readers.models import parse_eur_cents, parse_odds_decimal
from ..readers.selectors import TIPSPORT_SELECTORS as R
from .base import (ActiveSelectorMap, AdapterPrepareStatus, AnomalyCode, BaseBrowserExecutionAdapter,
                   PilotLockError, StornoResult, StornoStatus, _clean_ticket_id, _hit_proof_scope,
                   _is_unsafe_control)
from .driver import ActiveCdpElement, ActiveCdpPageDriver, BrowserDriverError, NavigationResponse

_MATCH = re.compile(r'https://www\.tipsport\.sk/kurzy/zapas/[\w-]+/([0-9]+)(?:/co-sa-tipuje)?/?')
_PRICE = re.compile(r'[0-9]+\.[0-9]{2}')
_OPP_ROW = re.compile(r'oppRow\|\|([0-9]+)\|\|([0-9]+)\|\|([0-9]+\.[0-9]{2})\|\|([0-9]+)')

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
    stake_cap_banner=R.stake_cap_banner, submit_button=('[data-atid="btnSubmit"]', 'button[data-atid="btn-betTicket"]'),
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
        if len(receipts) > 1:
            return self._ambiguous_receipt()
        if not receipts:
            return None
        tid = _clean_ticket_id(receipts[0].get_attribute('data-ticket-id'))
        receipt = super()._inspect_receipt_modal() if tid else None
        return receipt if receipt and (receipt['ticket_id'] == tid or receipt['raw_status'] == 'multiple_receipts') else None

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


_TIPSPORT_PAYOUT_TEXT_RE = re.compile(
    r"Možná\s+výhra\s*([0-9][0-9\s\u00a0]*(?:[.,][0-9]{1,2})?)\s*(?:€|EUR\b)",
    re.IGNORECASE,
)


# The collector names a BTTS market by its table (mapping._DETAIL_BTTS); the slip appends the box
# threshold: 'Každý tím dá v zápase 1 a viac gólov: Nie' (12 attempts, 2026-12-23 14:18-15:29).
# Mapping classifies only the '1 a viac gólov' box, so no other threshold, and the bare table label
# (threshold not shown), may verify. Half-time tables keep the exact label until their slip is evidenced.
_SLIP_BOX_LABELS = {('Každý tím dá v zápase', 'Áno'): 'Každý tím dá v zápase 1 a viac gólov: Áno',
                    ('Každý tím dá v zápase', 'Nie'): 'Každý tím dá v zápase 1 a viac gólov: Nie'}
_BOXED_TABLES = frozenset(table for table, _ in _SLIP_BOX_LABELS)


def _collapse_ws(text: str) -> str:
    return " ".join((text or "").split())


def _nonempty_lines(text: str) -> list[str]:
    return [ln.strip() for ln in (text or "").splitlines() if ln.strip()]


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


_SHELL = 'https://www.tipsport.sk/'
_AVATAR = 'div[class*="ClientMenu-styled__Avatar"]'
_DEPOSIT = 'a[href="/moj-ucet/vlozit-peniaze"]'


# Only the application router changes the offer. An existing card, URL change or
# another match's prices are not evidence that the requested detail was loaded.
_ROUTE_MATCH = r"""async ({target, shell, selector, prefix, suffix}) => {
    if (location.href !== shell || window !== top || document.readyState === 'loading') return 'blocked';
    if (document.querySelector(selector) || typeof getEventListeners !== 'function'
        || !getEventListeners(window).popstate?.length) return 'full';
    history.pushState({}, '', target);
    window.dispatchEvent(new PopStateEvent('popstate'));
    return new Promise(resolve => {
        const finish = result => { observer.disconnect(); clearTimeout(timer); resolve(result); };
        const check = () => {
            if (location.href !== target) return finish('blocked');
            const matches = document.querySelectorAll(selector);
            if (matches.length > 1) return finish('blocked');
            const el = matches[0];
            if (!el) return;
            const key = el.getAttribute('data-atid') || '';
            if (!key.startsWith(prefix) || !key.endsWith(suffix)) return;
            if (!/^[0-9]+\.[0-9]{2}$/.test(key.slice(prefix.length, -suffix.length))) return;
            const rect = el.getBoundingClientRect();
            if (rect.width && rect.height && el.innerText.trim()) finish('ready');
        };
        const observer = new MutationObserver(check);
        const timer = setTimeout(() => finish('timeout'), 5500);
        observer.observe(document, {subtree:true, childList:true, characterData:true, attributes:true});
        check();
    });
}"""


def _main_document(driver, url):
    frame = driver._send('Page.getFrameTree').get('frameTree', {}).get('frame', {})
    if (frame.get('url') != url or frame.get('urlFragment') or frame.get('unreachableUrl')
            or not frame.get('id') or not frame.get('loaderId')):
        return None
    return frame['id'], frame['loaderId']


def _route_blocked(driver, frame_id=None, *, initial_target=None):
    for event in driver._client.drain_events():
        if event.get('sessionId') and event['sessionId'] != driver._session_id:
            continue
        if event.get('method') == 'Page.javascriptDialogOpening':
            return 'javascript_dialog_blocking'
        params = event.get('params') or {}
        if (frame_id and event.get('method') == 'Page.navigatedWithinDocument'
                and params.get('frameId') == frame_id):
            # Hydration rewrites the identical URL twice. Before binding reject even
            # a transient detour; after binding every history event invalidates proof.
            if initial_target is None or params.get('url') != initial_target:
                return 'tipsport_route_changed'
        if event.get('method') != 'Network.responseReceived' or params.get('type') not in ('Document', 'XHR', 'Fetch'):
            continue
        response = params.get('response') or {}
        if response.get('status') in (401, 403, 407, 429):
            return f"tipsport_route_http_{int(response['status'])}"
        if any(k.lower() == 'cf-mitigated' for k in response.get('headers') or {}):
            return 'tipsport_route_challenge'
    return ''


class TipsportDryRunAdapter(BaseBrowserExecutionAdapter):
    """Preparation-only CDP adapter for TipsportSK. Never dismiss overlays, submit, or cancel."""

    BOOKMAKER = R.bookmaker
    _event_pattern = _MATCH
    _payout_may_blur = True

    def __init__(self, driver, **kwargs):
        if not isinstance(driver, ActiveCdpPageDriver):
            raise TypeError('Expected managed CDP slot')
        super().__init__(driver, bookmaker=self.BOOKMAKER, selectors=TIPSPORT_ACTIVE_SELECTORS, **kwargs)
        self._event_id = self._pick = None
        self._match_url = self._document_key = None
        self._route_invalid = False
        self._checking_shell = False

    def _audit_market_selectors(self, market, market_id, selection_id):
        if all(isinstance(i, str) and re.fullmatch(r'[0-9]+', i) for i in (selection_id, market_id)):
            return (f'[data-id="{selection_id}"][data-event-id="{market_id}"]',)
        return ()

    def _capture_dom_html(self, selectors=()):
        # ClientMenu is not always inside a header. Avoid capturing the entire document.
        if selectors == (*self._selectors.logged_in_indicators, *self._selectors.logged_out_indicators, 'header'):
            selectors = (*selectors, _AVATAR, _DEPOSIT)
        return super()._capture_dom_html(selectors)

    def _warm_navigation(self, url, market_id, selection_id):
        driver = self.driver
        shell = _main_document(driver, _SHELL)
        if not shell:
            return NavigationResponse(url, error_text='tipsport_shell_changed')
        self._checking_shell = True
        try:
            health = self.check_session_health(record_audit=False)
        finally:
            self._checking_shell = False
        if not health.healthy or self._overlay_visible() or 'chyba' in driver.title().lower():
            return NavigationResponse(_SHELL, error_text='tipsport_shell_blocked:' + health.status.value)
        if _main_document(driver, _SHELL) != shell:
            return NavigationResponse(url, error_text='tipsport_shell_changed')
        blocked = _route_blocked(driver)
        if blocked:
            return NavigationResponse(_SHELL, error_text=blocked)
        args = dict(target=url, shell=_SHELL, selector=self._audit_market[0],
                    prefix=f'content||ODD||{selection_id}||{market_id}||', suffix=f'||{self._event_id}')
        result = driver._send('Runtime.evaluate', {
            'expression': f'({_ROUTE_MATCH})({json.dumps(args)})',
            'returnByValue': True, 'awaitPromise': True, 'includeCommandLineAPI': True,
        }, timeout=6.5)
        driver._invalidate_doc_cache()
        verdict = result.get('result', {}).get('value')
        current = _main_document(driver, _SHELL if verdict == 'full' else url)
        blocked = _route_blocked(driver, shell[0], initial_target=url if verdict == 'ready' else None)
        if blocked:
            return NavigationResponse(url, error_text=blocked)
        if verdict == 'full' and current == shell:
            return None
        if verdict != 'ready' or current != shell:
            return NavigationResponse(url, error_text='tipsport_route_unverified')
        self._document_key = shell
        driver._input_guard = self._route_valid
        # Same-document navigation has no new main-document HTTP status.
        return NavigationResponse(url)

    def _open_match(self, url, market_id, selection_id):
        # The feed omits the offer tab. Pin the final URL before binding the document.
        url = url.rstrip('/').removesuffix('/co-sa-tipuje') + '/co-sa-tipuje'
        self._match_url = url
        driver = self.driver
        try:
            if (self._audit_market and driver._client is not None
                    and os.environ.get('PHASEB_WARM_SPA_SHELL', '1').strip() != '0'
                    and driver.url == _SHELL):
                enable = getattr(driver, 'ensure_network_enabled', None)
                if enable and not enable():
                    return NavigationResponse(url, error_text='cdp_transport_broken')
                response = self._warm_navigation(url, market_id, selection_id)
                if response is not None:
                    return response
            response = driver.goto(url)
            if not response.error_text:
                self._document_key = _main_document(driver, url)
                if self._document_key:
                    blocked = _route_blocked(driver, self._document_key[0], initial_target=url)
                    if blocked:
                        self._route_invalid = True
                        return NavigationResponse(url, error_text=blocked)
                    driver._input_guard = self._route_valid
            return response
        except (BrowserDriverError, TimeoutError):
            return NavigationResponse(url, error_text='tipsport_navigation_failed')

    def _route_valid(self):
        if not self._route_invalid and self.driver._client is not None:
            self._route_invalid = bool(_route_blocked(self.driver, self._document_key[0]))
        return not self._route_invalid

    def _on_event(self):
        if self._match_url is not None:
            try:
                return bool(self._document_key and _main_document(self.driver, self._match_url) == self._document_key
                            and self._route_valid())
            except (BrowserDriverError, TimeoutError):
                return False
        current = self._event_pattern.fullmatch(self.driver.url)
        return bool(current and self._event_id is not None and current[1] == self._event_id)

    def _overlay_visible(self):
        return any(e.is_visible() for e in self.driver.query_all('#tp-cookie,#tp-promo'))

    def _read_logged_in_and_balance(self):
        if not self._checking_shell and not self._on_event():
            return False, None, None, None
        logged_in, cents, _txt, sel = super()._read_logged_in_and_balance()
        if logged_in:
            if cents is None:
                cents = _extract_tipsport_balance_minor(self.driver)
            return True, cents, None, sel
        if (any(e.is_visible() for e in self.driver.query_all(_AVATAR))
                and any(e.is_visible() for e in self.driver.query_all(_DEPOSIT))):
            return True, _extract_tipsport_balance_minor(self.driver), None, _AVATAR
        return False, None, None, None

    @_hit_proof_scope
    def clear_betslip(self, *, audit=None, leg=None):
        eff_audit = self._resolve_audit(audit)
        is_empty, reason = self._is_betslip_clean_empty()
        if is_empty:
            self._record_audit(
                audit=eff_audit, leg=leg, state="CLEANUP", action="clear_betslip",
                outcome="ok", meta={"already_empty": True},
            )
            return True
        if not self._on_event():
            self._record_audit(
                audit=eff_audit, leg=leg, state="CLEANUP", action="clear_betslip",
                outcome="clear_incomplete", error="off_event",
            )
            return False
        remove_sels = ('[data-atid="ticketBuilderRemoveOppButton"]', '[data-atid="btnRemoveOpp"]')
        clicked_any = False
        last_sel = None
        last_xy = None
        last_err = reason
        for _ in range(3):
            wrapper = self._betslip_root()
            if wrapper is None:
                last_err = "betslip_wrapper_missing"
                break
            target_sel = None
            target_el = None
            for sel in remove_sels:
                try:
                    cands = [e for e in wrapper.query_all(sel) if e.is_visible()]
                except Exception:
                    continue
                if cands:
                    target_sel = sel
                    target_el = cands[0]
                    break
            if target_el is None:
                last_err = "remove_control_missing"
                break
            if _is_unsafe_control(target_el):
                last_err = "unsafe_remove_control"
                break
            last_sel = target_sel
            xy, xy_err = self._prepare_click_target(target_el)
            if xy_err is not None or xy is None:
                last_err = xy_err or "hit_target_blocked"
                break
            last_xy = xy
            try:
                target_el.click(timeout_ms=int(self._action_timeout_s * 1000))
            except _click_errors() as exc:
                last_err = f"remove_click_failed:{type(exc).__name__}"
                break
            clicked_any = True
            for attempt in range(31):
                if attempt:
                    self._driver.wait_ms(50)
                ok, rem_reason = self._is_betslip_clean_empty()
                if ok:
                    self._record_audit(
                        audit=eff_audit, leg=leg, state="CLEANUP", action="clear_betslip",
                        selector=last_sel, click_xy=last_xy, outcome="ok",
                        after_screenshot=self._safe_screenshot(),
                        dom_snapshot=self._capture_dom_html(self._selectors.betslip_wrapper),
                    )
                    return True
                last_err = rem_reason
        ok, final_reason = self._is_betslip_clean_empty()
        self._record_audit(
            audit=eff_audit, leg=leg, state="CLEANUP", action="clear_betslip",
            selector=last_sel, click_xy=last_xy,
            outcome="ok" if ok else "clear_incomplete",
            error=None if ok else (last_err if clicked_any or last_err else final_reason),
            after_screenshot=self._safe_screenshot(),
            dom_snapshot=self._capture_dom_html(self._selectors.betslip_wrapper),
        )
        return ok

    def prepare_leg(self, match_url, *args, fixture, **kwargs):
        match = self._event_pattern.fullmatch(match_url) if isinstance(match_url, str) else None
        if (not isinstance(fixture, str) or not re.fullmatch(r'[0-9]+', fixture)
                or not match or match[1] != fixture or self._event_id is not None):
            raise LiveExecutionForbiddenError('Unbound or repeated TipsportSK preparation')
        self._event_id = fixture
        self._pick = None
        kwargs.setdefault('allow_balance_below_stake', False)
        return super().prepare_leg(match_url, *args, **kwargs)

    def _confirmed_empty(self):
        if self._document_key and not self._on_event():
            return False, 'tipsport_document_changed'
        return super()._confirmed_empty()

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
        lines = _nonempty_lines(el.inner_text() or '')
        if (not el.is_visible() or not el.is_enabled() or _is_unsafe_control(el)
                or len(lines) != 2 or lines[0] != selection
                or not _PRICE.fullmatch(lines[1]) or Decimal(lines[1]) <= 1):
            return css, []
        key = f'{selection_id}||{market_id}||{lines[1]}||{self._event_id}'
        if el.get_attribute('data-atid') != 'content||ODD||' + key:
            return css, []
        self._pick = (key, event_name, market, selection, lines[1])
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
        if not self._pick or not self._on_event():
            return None
        key, _, _, selection, price = self._pick
        if isinstance(el, ActiveCdpElement):
            text = el._call_on_remote("""function(key) {
                const [id, market] = key.split('||');
                if (!this.isConnected || this.dataset.id !== id || this.dataset.eventId !== market
                    || this.dataset.atid !== 'content||ODD||' + key) return null;
                return this.innerText;
            }""", [{'value': key}])
        else:
            text = el.inner_text() if el.get_attribute('data-atid') == 'content||ODD||' + key else None
        return Decimal(price) if _nonempty_lines(text) == [selection, price] else None

    def _locate_stake_input(self):
        selector, field, error = super()._locate_stake_input()
        if field and (not self._on_event() or field.get_attribute('readonly') is not None
                      or (field.get_attribute('type') or 'text').lower() not in ('text', 'number', 'tel')):
            return selector, None, 'unsafe_stake_input'
        return selector, field, error

    def _read_payout_once(self):
        if not self._on_event():
            return None
        root = self._betslip_root()
        if root is None:
            return None
        payout = super()._read_betslip_payout_cents()
        if payout is not None:
            return payout
        try:
            text = root.inner_text() or ''
        except Exception:
            return None
        matches = _TIPSPORT_PAYOUT_TEXT_RE.findall(text)
        if len(matches) != 1:
            return None
        return parse_eur_cents(f'{matches[0]} EUR')

    def _read_betslip_payout_cents(self):
        # Live TipsportSK React betslip recalculates Možná výhra after txtAmountPaid blur.
        blurred = False
        before_payout = None
        stake_sel, stake_el, stake_err = self._locate_stake_input()
        if (
            stake_el is not None
            and stake_err is None
            and isinstance(stake_el, ActiveCdpElement)
            and self._stake_field_matches(stake_el, stake_sel)
        ):
            try:
                is_active = stake_el._call_on_remote('function(){return document.activeElement === this;}') is True
            except Exception:
                is_active = False
            if is_active:
                before_payout = self._read_payout_once()
                try:
                    stake_el._call_on_remote('function(){this.blur(); return true;}')
                    blurred = True
                except Exception:
                    blurred = False
        payout = self._read_payout_once()
        if not blurred:
            return payout
        if payout is not None and (before_payout is None or payout != before_payout):
            return payout
        waited_ms = 0
        while waited_ms < 450:
            step_ms = min(30, 450 - waited_ms)
            self._driver.wait_ms(step_ms)
            waited_ms += step_ms
            payout = self._read_payout_once()
            if payout is not None and (before_payout is None or payout != before_payout):
                return payout
            if before_payout is not None and payout == before_payout and waited_ms >= 270:
                return payout
        return payout

    def _read_betslip_leg_info(self, leg_el):
        info = super()._read_betslip_leg_info(leg_el)
        row = _OPP_ROW.fullmatch(leg_el.get_attribute('data-atid') or '')
        info['slip_key'] = [row[1], row[2], row[4]] if row else None
        if not self._pick:
            info.update(suspended=True, live_odds=None)
            return info
        key, event, market, selection, _price = self._pick
        sel_id, market_id = key.split('||')[:2]
        label = f'{market}: {selection}'
        # The slip re-prices the same pick in place: its key carries the current price.
        # IDs, event and labels stay exact; the caller compares the price with the minimum.
        for attempt in range(3):
            price = row[3] if row and [row[1], row[2], row[4]] == [sel_id, market_id, self._event_id] else None
            lines = _nonempty_lines(info['raw_text'])
            if price is None or (lines and lines[-1] == price) or attempt == 2:
                break
            self._driver.wait_ms(30)  # Text and key were read on opposite sides of one update.
            info = super()._read_betslip_leg_info(leg_el)
            row = _OPP_ROW.fullmatch(leg_el.get_attribute('data-atid') or '')
            info['slip_key'] = [row[1], row[2], row[4]] if row else None
        boxed = _SLIP_BOX_LABELS.get((market, selection))
        labels = {boxed} if boxed else set() if market in _BOXED_TABLES else {_collapse_ws(label)}
        if market == 'Výsledok':
            labels.add(_collapse_ws(f'Výsledok zápasu: {selection}'))
        live_ok = (
            price is not None
            and not info['suspended']
            and len(lines) >= 3
            and lines[-1] == price
            and _collapse_ws(lines[-3]).casefold() == _collapse_ws(event).casefold()
            and _collapse_ws(lines[-2]) in labels
        )
        info['own_row'] = price is not None
        on_event = self._on_event()
        if not on_event or not live_ok:
            predicate = next(name for name, ok in (
                ('event_url', on_event), ('selection_market_event_ids', price is not None),
                ('not_suspended', not info['suspended']), ('row_length', len(lines) >= 3),
                ('odds_check_failed', bool(lines) and lines[-1] == price),
                ('event_label', len(lines) >= 3 and _collapse_ws(lines[-3]).casefold() == _collapse_ws(event).casefold()),
                ('market_selection_label', False)) if not ok)
            self.r45_diagnostics = {'failed_predicate': predicate}
            info.update(suspended=True, live_odds=None)
        else:
            info.update(selection_id=sel_id, match_text=event,
                        selection_text=label, live_odds=parse_odds_decimal(price))
        return info

    def _is_requested_leg(self, info, **request):
        # The row key repeats the exact selection, market and event we clicked.
        return info.get('own_row') is True

    def _verify_betslip_leg_matches(self, leg_info, *, selection, selection_id):
        if not self._pick or leg_info.get('suspended'):
            return False
        key, _event, _market, choice, _price = self._pick
        return (
            key.split('||', 1)[0] == selection_id
            and leg_info.get('selection_id') == selection_id
            and choice == selection
        )

    def submit_leg(self, prepared_leg=None, *, dry_run=True, **kwargs):
        if (dry_run is not False or getattr(self, '_submit_trace', None) is None
                or self._last_owned_prepared is not prepared_leg):
            raise LiveExecutionForbiddenError('Supervised broker required')
        return super().submit_leg(prepared_leg, dry_run=False, **kwargs)

    def cancel_leg_online(self, *args, **kwargs):
        raise LiveExecutionForbiddenError('TipsportSK preparation only')
