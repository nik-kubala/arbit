"""Base strictly READ-ONLY browser reader implementation (Playwright & stdlib CDP compatible).

Hard architectural guarantee:
- ZERO clicks, ZERO form fills, ZERO key presses, ZERO submit calls, ZERO JS evaluation.
- Uses ONLY read-only Locator/Page/Frame inspection APIs.
- Fail-closed on every WAF/CAPTCHA/login/HTTP/iframe-origin gate.
"""
from __future__ import annotations

import re
import time
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Optional, Protocol, runtime_checkable
from urllib.parse import urlsplit

from ..journal import StornoConfirmationError
from ..storno import canonical_bookmaker
from .models import (
    AccessGateKind,
    AccessGateSignals,
    AccessGateVerdict,
    BetslipSelection,
    BetslipSnapshot,
    DualProofRefundObservation,
    LedgerCreditProof,
    OpenTicketRecord,
    OpenTicketsSnapshot,
    ReadOnlyProbeReport,
    StakeCapBanner,
    StornoButtonState,
    TicketIdCancelledProof,
    TicketReadStatus,
    TicketReceiptSnapshot,
    build_storno_policy_summary,
    parse_countdown_seconds,
    parse_eur_cents,
    parse_odds_decimal,
    parse_stake_cap_text,
    parse_ticket_status,
    pilot_cancelled_proof,
    complete_empty_ledger,
    refund_attributes,
    refund_error_code,
    refund_field,
    refund_ticket_rows,
    require_clear_refund_view,
    scan_refund_rows,
    sanitize_text,
    uses_pilot_refund_contract,
)
from .selectors import (
    BALANCE_DELTA_SELECTORS,
    BookmakerSelectorSpec,
    CANCELLATION_REF_SUBSELECTORS,
    LEDGER_AMOUNT_SUBSELECTORS,
    LEDGER_DESCRIPTION_SUBSELECTORS,
    LEDGER_ENTRY_ID_SUBSELECTORS,
    LEDGER_TICKET_ID_SUBSELECTORS,
    TICKET_ID_SUBSELECTORS,
    TICKET_MATCH_SUBSELECTORS,
    TICKET_ODDS_SUBSELECTORS,
    TICKET_PAYOUT_SUBSELECTORS,
    TICKET_PLACED_AT_SUBSELECTORS,
    TICKET_SELECTION_SUBSELECTORS,
    TICKET_STAKE_SUBSELECTORS,
    TICKET_STATUS_SUBSELECTORS,
    get_selector_spec,
)
from .waf import detect_access_gate


@runtime_checkable
class BookmakerReadOnlyReader(Protocol):
    """Strict read-only browser inspection protocol (ZERO submit/cancel/click methods)."""

    @property
    def bookmaker(self) -> str: ...

    @property
    def selector_spec(self) -> BookmakerSelectorSpec: ...

    def inspect_betslip(
        self,
        page: Any,
        *,
        response_meta: Any = None,
        observed_at: Optional[float] = None,
    ) -> BetslipSnapshot: ...

    def inspect_open_tickets(
        self,
        page: Any,
        *,
        response_meta: Any = None,
        observed_at: Optional[float] = None,
    ) -> OpenTicketsSnapshot: ...

    def inspect_ticket_receipt(
        self,
        page: Any,
        *,
        ticket_id: Optional[str] = None,
        response_meta: Any = None,
        observed_at: Optional[float] = None,
    ) -> TicketReceiptSnapshot: ...

    def detect_storno_button_state(
        self,
        page: Any,
        *,
        ticket_id: Optional[str] = None,
        response_meta: Any = None,
        observed_at: Optional[float] = None,
    ) -> StornoButtonState: ...

    def detect_stake_cap_banner(
        self,
        page: Any,
        *,
        response_meta: Any = None,
        observed_at: Optional[float] = None,
    ) -> StakeCapBanner: ...

    def probe_readonly_page(
        self,
        page: Any,
        *,
        ticket_id: Optional[str] = None,
        response_meta: Any = None,
        observed_at: Optional[float] = None,
    ) -> ReadOnlyProbeReport: ...


# ---------------------------------------------------------------------------
# Pure read-only Locator helper functions (Playwright & ReadOnlyCdpLocator)
# ---------------------------------------------------------------------------

def normalize_origin(url: Optional[str]) -> Optional[str]:
    """Return canonical ``scheme://host[:port]`` origin or None if opaque/invalid."""
    if not isinstance(url, str) or not url.strip():
        return None
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    host = (parts.hostname or "").lower()
    if not host:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _safe_url(page_or_frame: Any) -> str:
    try:
        return str(getattr(page_or_frame, "url", "") or "")
    except Exception:
        return ""


def _safe_title(page_or_frame: Any) -> str:
    try:
        fn = getattr(page_or_frame, "title", None)
        if callable(fn):
            return str(fn() or "")
    except Exception:
        return ""
    return ""


def _safe_count(scope: Any, selector: str) -> int:
    try:
        return int(scope.locator(selector).count())
    except Exception:
        return 0


def _safe_inner_text(locator: Any, *, timeout: int = 1500) -> str:
    try:
        try:
            txt = locator.inner_text(timeout=timeout)
        except TypeError:
            txt = locator.inner_text()
        if txt is not None:
            return str(txt).strip()
    except Exception:
        pass
    try:
        try:
            txt = locator.text_content(timeout=timeout)
        except TypeError:
            txt = locator.text_content()
        if txt is not None:
            return str(txt).strip()
    except Exception:
        pass
    return ""


def _safe_attr(locator: Any, attr_name: str, *, timeout: int = 1500) -> Optional[str]:
    try:
        try:
            val = locator.get_attribute(attr_name, timeout=timeout)
        except TypeError:
            val = locator.get_attribute(attr_name)
        return str(val).strip() if val is not None else None
    except Exception:
        return None


def _safe_input_value(locator: Any, *, timeout: int = 1500) -> Optional[str]:
    try:
        try:
            val = locator.input_value(timeout=timeout)
        except TypeError:
            val = locator.input_value()
        if val is not None:
            return str(val).strip()
    except Exception:
        pass
    return _safe_attr(locator, "value", timeout=timeout)


def _safe_is_visible(locator: Any) -> bool:
    try:
        return bool(locator.is_visible())
    except Exception:
        return False


def _safe_is_enabled(locator: Any) -> bool:
    try:
        aria = _safe_attr(locator, "aria-disabled")
        if aria is not None and aria.lower() == "true":
            return False
        disabled_attr = _safe_attr(locator, "disabled")
        if disabled_attr is not None:
            return False
        is_dis_fn = getattr(locator, "is_disabled", None)
        if callable(is_dis_fn) and bool(is_dis_fn()):
            return False
        is_en_fn = getattr(locator, "is_enabled", None)
        if callable(is_en_fn):
            return bool(is_en_fn())
        return True
    except Exception:
        return False


def _first_text(container: Any, selectors: Sequence[str]) -> Optional[str]:
    for sel in selectors:
        cnt = _safe_count(container, sel)
        if cnt <= 0:
            continue
        txt = _safe_inner_text(container.locator(sel).first)
        if txt:
            return txt
    return None


def _parse_int_attr(value: Optional[str]) -> Optional[int]:
    if value is None:
        return None
    s = value.strip()
    if not s or not re.fullmatch(r"-?[0-9]+", s):
        return None
    return int(s)


def _parse_float_attr(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    try:
        val = float(value.strip())
    except ValueError:
        return None
    return val if val == val and abs(val) != float("inf") else None


def _contains_exact_ticket_id(text: Optional[str], ticket_id: str) -> bool:
    """Return True iff ``ticket_id`` appears as a whole token (never matching T-123 inside T-1234)."""
    if not text or not ticket_id:
        return False
    pattern = r"(?<![A-Za-z0-9_-])" + re.escape(ticket_id) + r"(?![A-Za-z0-9_-])"
    return re.search(pattern, text) is not None


def _clean_ticket_id_text(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    cleaned = re.sub(r"^(?:ticket|tiket|id|#)\s*[:#]?\s*", "", raw, flags=re.IGNORECASE).strip()
    return cleaned or None


def _extract_odds_from_lines(lines: Sequence[str]) -> tuple[Optional[Decimal], Optional[str]]:
    """Find decimal odds > 1 in multiline text (reverse order prefers trailing price lines)."""
    for line in reversed(lines):
        s = line.strip()
        if not s:
            continue
        if re.fullmatch(r"@?\s*[0-9]+[.,][0-9]{1,4}", s):
            dec = parse_odds_decimal(s)
            if dec is not None:
                return dec, s
    for line in reversed(lines):
        dec = parse_odds_decimal(line)
        if dec is not None:
            return dec, line.strip()
    return None, None


class BaseReadOnlyReader:
    """Shared strictly read-only inspection engine for all 7 canonical bookmakers."""

    BOOKMAKER: str = ""

    def __init__(
        self,
        bookmaker: Optional[str] = None,
        *,
        allowed_frame_origins: Optional[Sequence[str]] = None,
    ) -> None:
        raw_book = bookmaker or self.BOOKMAKER
        if not raw_book:
            raise ValueError("bookmaker must be specified")
        self._bookmaker = canonical_bookmaker(raw_book)
        self._spec = get_selector_spec(self._bookmaker)

        origins_src = (
            allowed_frame_origins
            if allowed_frame_origins is not None
            else self._spec.allowed_frame_origins
        )
        normalized_origins: list[str] = []
        for origin in origins_src:
            norm = normalize_origin(origin)
            if norm is None:
                raise ValueError(f"Invalid allowed_frame_origin: {origin!r}")
            if norm not in normalized_origins:
                normalized_origins.append(norm)
        self._allowed_frame_origins: tuple[str, ...] = tuple(normalized_origins)

    @property
    def bookmaker(self) -> str:
        return self._bookmaker

    @property
    def selector_spec(self) -> BookmakerSelectorSpec:
        return self._spec

    @property
    def allowed_frame_origins(self) -> tuple[str, ...]:
        return self._allowed_frame_origins

    # ------------------------------------------------------------------
    # Access-gate & cross-origin iframe resolution (fail-closed)
    # ------------------------------------------------------------------

    def _resolve_scope(
        self,
        page: Any,
        *,
        response_meta: Any = None,
        observed_at: float,
    ) -> tuple[Optional[Any], Optional[str], AccessGateVerdict]:
        """Run access-gate check and (if required) exact-origin iframe selection fail-closed."""
        page_url = _safe_url(page)
        gate = detect_access_gate(
            page,
            self._bookmaker,
            response_meta=response_meta,
            observed_at=observed_at,
            allowed_frame_origins=self._allowed_frame_origins,
        )
        if gate.blocked:
            return None, None, gate

        if not self._spec.requires_iframe:
            return page, normalize_origin(page_url), gate

        # Iframe-hosted sportsbook (e.g. MonacoBetSK DualSoft): strict exact-origin matching.
        raw_frames = getattr(page, "frames", None)
        frames_list = list(raw_frames) if raw_frames is not None else []
        main_frame = getattr(page, "main_frame", None)

        child_frames: list[Any] = []
        for idx, frame in enumerate(frames_list):
            if main_frame is not None and frame is main_frame:
                continue
            if main_frame is None and idx == 0 and frame is page:
                continue
            child_frames.append(frame)

        allowed_set = set(self._allowed_frame_origins)
        matched: list[tuple[Any, str]] = []
        seen_origins: list[str] = []
        for frame in child_frames:
            f_origin = normalize_origin(_safe_url(frame))
            if f_origin is not None:
                seen_origins.append(f_origin)
                if f_origin in allowed_set:
                    matched.append((frame, f_origin))

        sanitized_url = sanitize_text(page_url) if page_url else None
        if len(matched) == 0:
            return (
                None,
                None,
                AccessGateVerdict(
                    blocked=True,
                    kind=AccessGateKind.FRAME_MISSING,
                    reason=(
                        f"{self._bookmaker} sportsbook iframe missing: expected exact origin in "
                        f"{self._allowed_frame_origins!r}, observed child origins={seen_origins!r}"
                    ),
                    http_status=gate.http_status,
                    url=sanitized_url,
                    header_hints=dict(gate.header_hints),
                    observed_at=observed_at,
                    signals=gate.signals,
                ),
            )
        if len(matched) > 1:
            return (
                None,
                None,
                AccessGateVerdict(
                    blocked=True,
                    kind=AccessGateKind.FRAME_AMBIGUOUS,
                    reason=(
                        f"{self._bookmaker} sportsbook iframe ambiguous: found {len(matched)} "
                        f"frames matching {self._allowed_frame_origins!r}"
                    ),
                    http_status=gate.http_status,
                    url=sanitized_url,
                    header_hints=dict(gate.header_hints),
                    observed_at=observed_at,
                    signals=gate.signals,
                ),
            )

        target_frame, matched_origin = matched[0]
        frame_gate = detect_access_gate(
            target_frame,
            self._bookmaker,
            response_meta=None,
            observed_at=observed_at,
        )
        if frame_gate.blocked:
            return None, matched_origin, frame_gate

        if frame_gate.signals.has_login_input and not gate.signals.has_login_input:
            gate = AccessGateVerdict.clear(
                url=gate.url,
                http_status=gate.http_status,
                header_hints=dict(gate.header_hints),
                observed_at=gate.observed_at,
                signals=AccessGateSignals(
                    has_login_input=True,
                    has_captcha=gate.signals.has_captcha,
                    has_challenge=gate.signals.has_challenge,
                    has_maintenance=gate.signals.has_maintenance,
                    has_geo_block=gate.signals.has_geo_block,
                    login_wall_blocking_content=gate.signals.login_wall_blocking_content,
                ),
            )

        return target_frame, matched_origin, gate

    # ------------------------------------------------------------------
    # Stake cap banner inspection
    # ------------------------------------------------------------------

    def _scan_stake_cap_in_scope(self, scope: Any) -> StakeCapBanner:
        for sel in self._spec.stake_cap_banner:
            cnt = _safe_count(scope, sel)
            if cnt <= 0:
                continue
            loc = scope.locator(sel)
            for i in range(min(cnt, 5)):
                item = loc.nth(i)
                txt = _safe_inner_text(item)
                if not txt:
                    continue
                parsed = parse_stake_cap_text(
                    txt,
                    selector_used=sel,
                    selector_status=self._spec.provisional_selector_status,
                )
                if parsed.detected:
                    return parsed
        return StakeCapBanner.none(selector_status=self._spec.provisional_selector_status)

    def detect_stake_cap_banner(
        self,
        page: Any,
        *,
        response_meta: Any = None,
        observed_at: Optional[float] = None,
    ) -> StakeCapBanner:
        now = float(observed_at) if observed_at is not None else time.time()
        scope, _origin, gate = self._resolve_scope(page, response_meta=response_meta, observed_at=now)
        if gate.blocked or scope is None:
            return StakeCapBanner.none(selector_status=self._spec.provisional_selector_status)
        return self._scan_stake_cap_in_scope(scope)

    # ------------------------------------------------------------------
    # Storno button & countdown inspection
    # ------------------------------------------------------------------

    def _scan_storno_in_container(
        self,
        container: Any,
        *,
        ticket_id: Optional[str],
        observed_at: float,
        gate: AccessGateVerdict,
    ) -> StornoButtonState:
        online_supported, policy_note = build_storno_policy_summary(self._bookmaker)

        btn_visible = False
        btn_enabled = False
        btn_label: Optional[str] = None
        found_button = False

        for sel in self._spec.storno_button:
            cnt = _safe_count(container, sel)
            if cnt <= 0:
                continue
            btn = container.locator(sel).first
            found_button = True
            btn_visible = _safe_is_visible(btn)
            btn_enabled = _safe_is_enabled(btn) if btn_visible else False
            btn_label = _safe_inner_text(btn) or None
            break

        countdown_text: Optional[str] = _first_text(container, self._spec.storno_countdown)
        remaining_seconds = parse_countdown_seconds(countdown_text)
        if remaining_seconds is None and btn_label:
            parsed_from_label = parse_countdown_seconds(btn_label)
            if parsed_from_label is not None:
                remaining_seconds = parsed_from_label
                if countdown_text is None:
                    countdown_text = btn_label

        effective_note = policy_note
        if not online_supported and found_button and btn_visible:
            effective_note = f"policy_override(online_unsupported): {policy_note}"

        return StornoButtonState(
            bookmaker=self._bookmaker,
            ticket_id=ticket_id,
            observed_at=observed_at,
            visible=btn_visible,
            enabled=btn_enabled,
            remaining_seconds=remaining_seconds,
            countdown_text=countdown_text,
            button_label=btn_label,
            online_storno_supported=online_supported,
            policy_note=effective_note,
            gate=gate,
            selector_status=self._spec.provisional_selector_status,
        )

    def _find_ticket_container(self, scope: Any, ticket_id: str) -> Optional[Any]:
        """Locate a receipt or open-ticket container bound strictly to ``ticket_id`` read-only."""
        for selectors in (self._spec.ticket_receipt, self._spec.open_ticket_row):
            for sel in selectors:
                cnt = _safe_count(scope, sel)
                if cnt <= 0:
                    continue
                loc = scope.locator(sel)
                for i in range(min(cnt, 25)):
                    item = loc.nth(i)
                    attr_tid = _clean_ticket_id_text(
                        _safe_attr(item, "data-ticket-id") or _safe_attr(item, "data-id")
                    )
                    if attr_tid is not None:
                        if attr_tid == ticket_id:
                            return item
                        continue
                    sub_tid = _first_text(item, TICKET_ID_SUBSELECTORS)
                    cleaned_sub = _clean_ticket_id_text(sub_tid)
                    if cleaned_sub is not None:
                        if cleaned_sub == ticket_id:
                            return item
                        if _contains_exact_ticket_id(sub_tid, ticket_id):
                            return item
        return None

    def detect_storno_button_state(
        self,
        page: Any,
        *,
        ticket_id: Optional[str] = None,
        response_meta: Any = None,
        observed_at: Optional[float] = None,
    ) -> StornoButtonState:
        now = float(observed_at) if observed_at is not None else time.time()
        online_supported, policy_note = build_storno_policy_summary(self._bookmaker)
        scope, _origin, gate = self._resolve_scope(page, response_meta=response_meta, observed_at=now)
        if gate.blocked or scope is None:
            return StornoButtonState(
                bookmaker=self._bookmaker,
                ticket_id=ticket_id,
                observed_at=now,
                visible=False,
                enabled=False,
                remaining_seconds=None,
                countdown_text=None,
                button_label=None,
                online_storno_supported=online_supported,
                policy_note=policy_note,
                gate=gate,
                selector_status=self._spec.provisional_selector_status,
            )

        if ticket_id is not None:
            clean_tid = ticket_id.strip()
            container = self._find_ticket_container(scope, clean_tid) if clean_tid else None
            if container is None:
                return StornoButtonState(
                    bookmaker=self._bookmaker,
                    ticket_id=ticket_id,
                    observed_at=now,
                    visible=False,
                    enabled=False,
                    remaining_seconds=None,
                    countdown_text=None,
                    button_label=None,
                    online_storno_supported=online_supported,
                    policy_note=policy_note,
                    gate=gate,
                    selector_status=self._spec.provisional_selector_status,
                )
            target = container
        else:
            target = scope
        return self._scan_storno_in_container(
            target,
            ticket_id=ticket_id,
            observed_at=now,
            gate=gate,
        )

    # ------------------------------------------------------------------
    # Betslip inspection (overridable hooks for bookmaker DOM quirks)
    # ------------------------------------------------------------------

    def _parse_betslip_leg(self, leg_locator: Any) -> BetslipSelection:
        """Default read-only betslip leg parser (subclassed for bookmaker-specific DOM)."""
        sel_id = _safe_attr(leg_locator, "data-selection-id")
        if not sel_id:
            for id_sel in self._spec.betslip_selection_id:
                if _safe_count(leg_locator, id_sel) > 0:
                    el = leg_locator.locator(id_sel).first
                    sel_id = (
                        _safe_attr(el, "data-selection-id")
                        or _safe_attr(el, "data-dualsoft-selection-id")
                    )
                    if sel_id:
                        break
        if not sel_id:
            sel_id = _safe_attr(leg_locator, "data-id") or _safe_attr(leg_locator, "id")

        match_text = _first_text(leg_locator, self._spec.betslip_match) or ""
        selection_text = _first_text(leg_locator, self._spec.betslip_selection) or ""
        raw_odds_text = _first_text(leg_locator, self._spec.betslip_odds)
        live_odds: Optional[Decimal] = parse_odds_decimal(raw_odds_text) if raw_odds_text else None
        if live_odds is None:
            odds_attr = _safe_attr(leg_locator, "data-odds")
            if odds_attr:
                live_odds = parse_odds_decimal(odds_attr)
                raw_odds_text = raw_odds_text or odds_attr

        full_text = _safe_inner_text(leg_locator)
        lines = [ln.strip() for ln in full_text.splitlines() if ln.strip()]
        if live_odds is None and lines:
            live_odds, fallback_raw = _extract_odds_from_lines(lines)
            if fallback_raw and not raw_odds_text:
                raw_odds_text = fallback_raw
        if not match_text and lines:
            match_text = lines[0]
        if not selection_text and len(lines) >= 2:
            for ln in lines[1:]:
                if raw_odds_text and ln == raw_odds_text:
                    continue
                selection_text = ln
                break

        suspended = any(_safe_count(leg_locator, s) > 0 for s in self._spec.betslip_suspended)
        if not suspended:
            susp_attr = _safe_attr(leg_locator, "data-suspended")
            if susp_attr and susp_attr.lower() == "true":
                suspended = True

        return BetslipSelection(
            match_text=match_text,
            selection_text=selection_text,
            live_odds=live_odds,
            selection_id=sel_id,
            suspended=suspended,
            raw_odds_text=raw_odds_text,
        )

    def _extract_betslip_selections(self, scope: Any) -> tuple[list[BetslipSelection], list[str]]:
        """Locate betslip leg rows and parse them into ``BetslipSelection`` objects."""
        search_root = scope
        for wrap_sel in self._spec.betslip_wrapper:
            if _safe_count(scope, wrap_sel) > 0:
                search_root = scope.locator(wrap_sel).first
                break

        warnings: list[str] = []
        selections: list[BetslipSelection] = []
        for leg_sel in self._spec.betslip_leg:
            cnt = _safe_count(search_root, leg_sel)
            if cnt <= 0:
                continue
            loc = search_root.locator(leg_sel)
            for i in range(min(cnt, 50)):
                selections.append(self._parse_betslip_leg(loc.nth(i)))
            break

        # Cross-check if wrapper hid legs located outside it.
        if not selections and search_root is not scope:
            for leg_sel in self._spec.betslip_leg:
                cnt = _safe_count(scope, leg_sel)
                if cnt <= 0:
                    continue
                loc = scope.locator(leg_sel)
                for i in range(min(cnt, 50)):
                    selections.append(self._parse_betslip_leg(loc.nth(i)))
                break

        return selections, warnings

    def _check_betslip_empty(self, scope: Any, selections: Sequence[BetslipSelection]) -> bool:
        if selections:
            return False
        for sel in self._spec.betslip_empty_markers:
            if _safe_count(scope, sel) <= 0:
                continue
            txt = _safe_inner_text(scope.locator(sel).first)
            if not self._spec.betslip_empty_texts:
                return True
            if any(marker.lower() in txt.lower() for marker in self._spec.betslip_empty_texts):
                return True
        if self._spec.betslip_empty_texts and _safe_count(scope, "body") > 0:
            body_txt = _safe_inner_text(scope.locator("body").first)
            if any(marker.lower() in body_txt.lower() for marker in self._spec.betslip_empty_texts):
                return True
        return True

    def _read_current_stake_cents(self, scope: Any) -> Optional[int]:
        for sel in self._spec.betslip_stake_input:
            if _safe_count(scope, sel) <= 0:
                continue
            raw = _safe_input_value(scope.locator(sel).first)
            if raw:
                parsed = parse_eur_cents(raw)
                if parsed is not None:
                    return parsed
        return None

    def _read_potential_payout_cents(self, scope: Any) -> Optional[int]:
        for sel in self._spec.betslip_payout:
            if _safe_count(scope, sel) <= 0:
                continue
            txt = _safe_inner_text(scope.locator(sel).first)
            if txt:
                parsed = parse_eur_cents(txt)
                if parsed is not None:
                    return parsed
        return None

    def inspect_betslip(
        self,
        page: Any,
        *,
        response_meta: Any = None,
        observed_at: Optional[float] = None,
    ) -> BetslipSnapshot:
        now = float(observed_at) if observed_at is not None else time.time()
        page_url = sanitize_text(_safe_url(page))
        scope, origin, gate = self._resolve_scope(page, response_meta=response_meta, observed_at=now)
        if gate.blocked or scope is None:
            return BetslipSnapshot(
                bookmaker=self._bookmaker,
                observed_at=now,
                selections=(),
                is_empty=True,
                current_stake_cents=None,
                potential_payout_cents=None,
                stake_cap_banner=StakeCapBanner.none(selector_status=self._spec.provisional_selector_status),
                gate=gate,
                page_url=page_url,
                frame_origin=origin,
                selector_status=self._spec.betslip_selector_status,
                warnings=(f"blocked:{gate.kind.value}",),
            )

        selections, warnings = self._extract_betslip_selections(scope)
        is_empty = self._check_betslip_empty(scope, selections)
        current_stake = self._read_current_stake_cents(scope)
        potential_payout = self._read_potential_payout_cents(scope)
        cap_banner = self._scan_stake_cap_in_scope(scope)

        return BetslipSnapshot(
            bookmaker=self._bookmaker,
            observed_at=now,
            selections=tuple(selections),
            is_empty=is_empty,
            current_stake_cents=current_stake,
            potential_payout_cents=potential_payout,
            stake_cap_banner=cap_banner,
            gate=gate,
            page_url=page_url,
            frame_origin=origin,
            selector_status=self._spec.betslip_selector_status,
            warnings=tuple(warnings),
        )

    # ------------------------------------------------------------------
    # Open tickets inspection
    # ------------------------------------------------------------------

    def _extract_ticket_fields(self, container: Any) -> dict[str, Any]:
        tid = (
            _safe_attr(container, "data-ticket-id")
            or _safe_attr(container, "data-id")
            or _first_text(container, TICKET_ID_SUBSELECTORS)
        )
        if tid and not (uses_pilot_refund_contract(self._bookmaker) and _safe_attr(container, "data-ticket-id")):
            tid = re.sub(r"^(?:ticket|tiket|id|#)\s*[:#]?\s*", "", tid, flags=re.IGNORECASE).strip()

        raw_status = (
            _safe_attr(container, "data-ticket-status")
            or _safe_attr(container, "data-status")
            or _first_text(container, TICKET_STATUS_SUBSELECTORS)
        )
        status = parse_ticket_status(raw_status)

        match_text = _first_text(container, TICKET_MATCH_SUBSELECTORS) or ""
        selection_text = _first_text(container, TICKET_SELECTION_SUBSELECTORS) or ""

        raw_odds = _safe_attr(container, "data-odds") or _first_text(container, TICKET_ODDS_SUBSELECTORS)
        odds = parse_odds_decimal(raw_odds) if raw_odds else None

        stake_cents = _parse_int_attr(_safe_attr(container, "data-stake-cents"))
        if stake_cents is None:
            raw_stake = _safe_attr(container, "data-stake") or _first_text(container, TICKET_STAKE_SUBSELECTORS)
            stake_cents = parse_eur_cents(raw_stake)

        payout_cents = _parse_int_attr(_safe_attr(container, "data-payout-cents"))
        if payout_cents is None:
            raw_payout = _safe_attr(container, "data-payout") or _first_text(container, TICKET_PAYOUT_SUBSELECTORS)
            payout_cents = parse_eur_cents(raw_payout)

        placed_at_text = (
            _safe_attr(container, "data-placed-at")
            or _first_text(container, TICKET_PLACED_AT_SUBSELECTORS)
        )

        return {
            "ticket_id": tid or None,
            "status": status,
            "raw_status": raw_status or "",
            "match_text": match_text,
            "selection_text": selection_text,
            "odds": odds,
            "stake_cents": stake_cents,
            "potential_payout_cents": payout_cents,
            "placed_at_text": placed_at_text,
        }

    def inspect_open_tickets(
        self,
        page: Any,
        *,
        response_meta: Any = None,
        observed_at: Optional[float] = None,
    ) -> OpenTicketsSnapshot:
        now = float(observed_at) if observed_at is not None else time.time()
        page_url = sanitize_text(_safe_url(page))
        scope, origin, gate = self._resolve_scope(page, response_meta=response_meta, observed_at=now)
        if gate.blocked or scope is None:
            return OpenTicketsSnapshot(
                bookmaker=self._bookmaker,
                observed_at=now,
                tickets=(),
                gate=gate,
                page_url=page_url,
                frame_origin=origin,
                selector_status=self._spec.provisional_selector_status,
                warnings=(f"blocked:{gate.kind.value}",),
            )

        records: list[OpenTicketRecord] = []
        seen_ids: set[str] = set()
        for row_sel in self._spec.open_ticket_row:
            cnt = _safe_count(scope, row_sel)
            if cnt <= 0:
                continue
            loc = scope.locator(row_sel)
            for i in range(min(cnt, 100)):
                row = loc.nth(i)
                fields = self._extract_ticket_fields(row)
                tid = fields["ticket_id"]
                if not tid:
                    continue
                if tid in seen_ids:
                    continue
                seen_ids.add(tid)
                storno_state = self._scan_storno_in_container(
                    row,
                    ticket_id=tid,
                    observed_at=now,
                    gate=gate,
                )
                records.append(
                    OpenTicketRecord(
                        ticket_id=tid,
                        status=fields["status"],
                        match_text=fields["match_text"],
                        selection_text=fields["selection_text"],
                        odds=fields["odds"],
                        stake_cents=fields["stake_cents"],
                        potential_payout_cents=fields["potential_payout_cents"],
                        storno_state=storno_state,
                        placed_at_text=fields["placed_at_text"],
                    )
                )
            break

        return OpenTicketsSnapshot(
            bookmaker=self._bookmaker,
            observed_at=now,
            tickets=tuple(records),
            gate=gate,
            page_url=page_url,
            frame_origin=origin,
            selector_status=self._spec.provisional_selector_status,
        )

    # ------------------------------------------------------------------
    # Ticket receipt + Dual-Proof refund inspection
    # ------------------------------------------------------------------

    def _extract_cancelled_proof(
        self,
        receipt_el: Any,
        *,
        ticket_id: str,
        status: TicketReadStatus,
        raw_status: str,
        page_url: str,
        observed_at: float,
    ) -> Optional[TicketIdCancelledProof]:
        if status != TicketReadStatus.CANCELLED:
            return None
        if uses_pilot_refund_contract(self._bookmaker):
            return pilot_cancelled_proof(
                refund_attributes(receipt_el), ticket_id=ticket_id, bookmaker=self._bookmaker,
                observed_at=observed_at, raw_status=raw_status, page_url=page_url,
                visible_ticket=refund_field(receipt_el, TICKET_ID_SUBSELECTORS),
                visible_ref=refund_field(receipt_el, CANCELLATION_REF_SUBSELECTORS),
                visible_status=refund_field(receipt_el, TICKET_STATUS_SUBSELECTORS),
            )
        cancel_ref = (
            _safe_attr(receipt_el, "data-cancellation-ref")
            or _safe_attr(receipt_el, "data-storno-ref")
            or _first_text(receipt_el, CANCELLATION_REF_SUBSELECTORS)
        )
        if not cancel_ref:
            return None
        cancel_ref = re.sub(
            r"^(?:ref|storno\s*ref|cancellation\s*ref)\s*[:#]?\s*",
            "",
            cancel_ref,
            flags=re.IGNORECASE,
        ).strip()
        if not cancel_ref:
            return None
        cancelled_at = _parse_float_attr(_safe_attr(receipt_el, "data-cancelled-at"))
        if cancelled_at is None:
            cancelled_at = observed_at
        evidence_type = (
            _safe_attr(receipt_el, "data-evidence-type") or "provider_ticket_cancelled"
        )
        return TicketIdCancelledProof(
            ticket_id=ticket_id,
            bookmaker=self._bookmaker,
            cancellation_ref=cancel_ref,
            cancelled_at=cancelled_at,
            evidence_type=evidence_type,
            raw_status_text=raw_status,
            source_url=page_url,
        )

    def _extract_ledger_credit_proof(
        self,
        scope: Any,
        *,
        ticket_id: str,
        observed_at: float,
        strict: bool = False,
    ) -> Optional[LedgerCreditProof]:
        if uses_pilot_refund_contract(self._bookmaker):
            return scan_refund_rows(
                scope, self._spec, bookmaker=self._bookmaker,
                ticket_id=ticket_id, observed_at=observed_at, strict=strict,
            )
        for row_sel in self._spec.ledger_credit_row:
            cnt = _safe_count(scope, row_sel)
            if cnt <= 0:
                continue
            loc = scope.locator(row_sel)
            for i in range(min(cnt, 100)):
                row = loc.nth(i)
                raw_row_tid = _safe_attr(row, "data-ticket-id") or _first_text(
                    row, LEDGER_TICKET_ID_SUBSELECTORS
                )
                row_tid = _clean_ticket_id_text(raw_row_tid)
                desc = _first_text(row, LEDGER_DESCRIPTION_SUBSELECTORS) or _safe_inner_text(row)
                if row_tid is not None:
                    if row_tid != ticket_id:
                        continue
                else:
                    if not _contains_exact_ticket_id(desc, ticket_id):
                        continue

                entry_id = (
                    _safe_attr(row, "data-ledger-entry-id")
                    or _safe_attr(row, "data-entry-id")
                    or _safe_attr(row, "data-id")
                    or _first_text(row, LEDGER_ENTRY_ID_SUBSELECTORS)
                )
                if not entry_id:
                    continue
                entry_id = re.sub(
                    r"^(?:entry|ledger\s*id|id|#)\s*[:#]?\s*", "", entry_id, flags=re.IGNORECASE
                ).strip()

                refunded_cents = _parse_int_attr(
                    _safe_attr(row, "data-refunded-cents") or _safe_attr(row, "data-amount-cents")
                )
                if refunded_cents is None:
                    amt_text = _first_text(row, LEDGER_AMOUNT_SUBSELECTORS)
                    refunded_cents = parse_eur_cents(amt_text)
                if refunded_cents is None or refunded_cents <= 0:
                    continue

                confirmed_at = _parse_float_attr(_safe_attr(row, "data-confirmed-at"))
                if confirmed_at is None:
                    confirmed_at = observed_at

                source = _safe_attr(row, "data-ledger-source") or "ledger_credit"
                currency = _safe_attr(row, "data-currency") or "EUR"

                return LedgerCreditProof(
                    ticket_id=row_tid if row_tid is not None else ticket_id,
                    bookmaker=self._bookmaker,
                    ledger_entry_id=entry_id,
                    refunded_cents=refunded_cents,
                    confirmed_at=confirmed_at,
                    currency=currency,
                    source=source,
                    raw_description=desc,
                )
        return None

    def _extract_balance_delta_cents(self, scope: Any) -> Optional[int]:
        for sel in BALANCE_DELTA_SELECTORS:
            if _safe_count(scope, sel) <= 0:
                continue
            el = scope.locator(sel).first
            attr_val = _parse_int_attr(_safe_attr(el, "data-balance-delta-cents"))
            if attr_val is not None:
                return attr_val
            txt = _safe_inner_text(el)
            parsed = parse_eur_cents(txt)
            if parsed is not None:
                return parsed
        return None

    def inspect_ticket_receipt(
        self,
        page: Any,
        *,
        ticket_id: Optional[str] = None,
        response_meta: Any = None,
        observed_at: Optional[float] = None,
    ) -> TicketReceiptSnapshot:
        now = float(observed_at) if observed_at is not None else time.time()
        page_url = sanitize_text(_safe_url(page))
        online_supported, policy_note = build_storno_policy_summary(self._bookmaker)
        scope, origin, gate = self._resolve_scope(page, response_meta=response_meta, observed_at=now)

        empty_storno = StornoButtonState(
            bookmaker=self._bookmaker,
            ticket_id=ticket_id,
            observed_at=now,
            visible=False,
            enabled=False,
            remaining_seconds=None,
            countdown_text=None,
            button_label=None,
            online_storno_supported=online_supported,
            policy_note=policy_note,
            gate=gate,
            selector_status=self._spec.provisional_selector_status,
        )
        if gate.blocked or scope is None:
            return TicketReceiptSnapshot(
                bookmaker=self._bookmaker,
                observed_at=now,
                ticket_id=ticket_id,
                status=TicketReadStatus.UNKNOWN,
                match_text=None,
                selection_text=None,
                odds=None,
                stake_cents=None,
                offered_max_stake_cents=None,
                stake_cap_banner=StakeCapBanner.none(selector_status=self._spec.provisional_selector_status),
                storno_state=empty_storno,
                ticket_id_cancelled_proof=None,
                ledger_credit_proof=None,
                dual_proof_refund=None,
                gate=gate,
                page_url=page_url,
                frame_origin=origin,
                selector_status=self._spec.provisional_selector_status,
                warnings=(f"blocked:{gate.kind.value}",),
            )

        pilot = uses_pilot_refund_contract(self._bookmaker)
        view_conflict = False
        if pilot:
            try:
                require_clear_refund_view(scope, self._spec)
            except StornoConfirmationError:
                view_conflict = True
        receipt_el: Optional[Any] = None
        explicit_tid = ticket_id.strip() if ticket_id is not None else None
        if pilot:
            # A selector union visits each DOM receipt once. Do not select a
            # convenient first match when another receipt contradicts it.
            loc = scope.locator(",".join(self._spec.ticket_receipt))
            count = loc.count()
            if count <= 100:
                for i in range(count):
                    cand = loc.nth(i)
                    if ticket_id is not None and self._extract_ticket_fields(cand)["ticket_id"] != ticket_id:
                        continue
                    if receipt_el is not None or not cand.is_visible():
                        receipt_el = None
                        break
                    receipt_el = cand
        elif ticket_id is None or explicit_tid:
            for sel in self._spec.ticket_receipt:
                cnt = _safe_count(scope, sel)
                if cnt <= 0:
                    continue
                loc = scope.locator(sel)
                if explicit_tid is not None:
                    for i in range(min(cnt, 25)):
                        cand = loc.nth(i)
                        f = self._extract_ticket_fields(cand)
                        if f["ticket_id"] == explicit_tid:
                            receipt_el = cand
                            break
                else:
                    receipt_el = loc.first
                if receipt_el is not None:
                    break

        if receipt_el is None:
            if ticket_id is not None:
                # Fail closed: NEVER fall back to page-level scope when an explicit
                # ticket_id is absent (prevents cross-ticket storno/receipt misattribution).
                return TicketReceiptSnapshot(
                    bookmaker=self._bookmaker,
                    observed_at=now,
                    ticket_id=ticket_id,
                    status=TicketReadStatus.UNKNOWN,
                    match_text=None,
                    selection_text=None,
                    odds=None,
                    stake_cents=None,
                    offered_max_stake_cents=None,
                    stake_cap_banner=StakeCapBanner.none(
                        selector_status=self._spec.provisional_selector_status
                    ),
                    storno_state=empty_storno,
                    ticket_id_cancelled_proof=None,
                    ledger_credit_proof=None,
                    dual_proof_refund=None,
                    gate=gate,
                    page_url=page_url,
                    frame_origin=origin,
                    selector_status=self._spec.provisional_selector_status,
                    warnings=("ticket_id_not_found",),
                )
            cap_banner = self._scan_stake_cap_in_scope(scope)
            storno_state = self._scan_storno_in_container(
                scope,
                ticket_id=None,
                observed_at=now,
                gate=gate,
            )
            return TicketReceiptSnapshot(
                bookmaker=self._bookmaker,
                observed_at=now,
                ticket_id=None,
                status=TicketReadStatus.UNKNOWN,
                match_text=None,
                selection_text=None,
                odds=None,
                stake_cents=None,
                offered_max_stake_cents=cap_banner.offered_max_stake_cents if cap_banner.detected else None,
                stake_cap_banner=cap_banner,
                storno_state=storno_state,
                ticket_id_cancelled_proof=None,
                ledger_credit_proof=None,
                dual_proof_refund=None,
                gate=gate,
                page_url=page_url,
                frame_origin=origin,
                selector_status=self._spec.provisional_selector_status,
                warnings=("ticket_receipt_not_found",),
            )

        fields = self._extract_ticket_fields(receipt_el)
        resolved_tid = fields["ticket_id"] or ticket_id

        cap_banner = self._scan_stake_cap_in_scope(receipt_el)
        if not cap_banner.detected and ticket_id is None:
            cap_banner = self._scan_stake_cap_in_scope(scope)
        offered_max = _parse_int_attr(_safe_attr(receipt_el, "data-offered-max-stake-cents"))
        if offered_max is None and cap_banner.detected:
            offered_max = cap_banner.offered_max_stake_cents

        storno_state = self._scan_storno_in_container(
            receipt_el,
            ticket_id=resolved_tid,
            observed_at=now,
            gate=gate,
        )

        cancelled_proof: Optional[TicketIdCancelledProof] = None
        ledger_proof: Optional[LedgerCreditProof] = None
        dual_proof: Optional[DualProofRefundObservation] = None
        warnings = ()
        if resolved_tid:
            try:
                proof_row = receipt_el
                if view_conflict:
                    raise StornoConfirmationError("refund_conflict")
                if pilot and fields["status"] == TicketReadStatus.CANCELLED:
                    require_clear_refund_view(scope, self._spec)
                    selector = ",".join((*self._spec.open_ticket_row, *self._spec.ticket_receipt))
                    rows = refund_ticket_rows(scope, selector, self._bookmaker, resolved_tid)
                    if len(rows) != 1:
                        raise StornoConfirmationError("refund_conflict")
                    proof_row = rows[0]
                cancelled_proof = self._extract_cancelled_proof(
                    proof_row, ticket_id=resolved_tid, status=fields["status"], raw_status=fields["raw_status"],
                    page_url=page_url, observed_at=now,
                )
                balance_delta = self._extract_balance_delta_cents(scope)
                if pilot:
                    require_clear_refund_view(scope, self._spec)
                ledger_proof = self._extract_ledger_credit_proof(
                    scope, ticket_id=resolved_tid, observed_at=now, strict=True,
                )
                if pilot:
                    require_clear_refund_view(scope, self._spec)
                    if (cancelled_proof is None or not fields["ticket_id"]
                            or ticket_id is not None and ticket_id != resolved_tid):
                        cancelled_proof = ledger_proof = balance_delta = None
                    elif ledger_proof is None:
                        if not complete_empty_ledger(scope, self._spec, self._bookmaker, resolved_tid):
                            cancelled_proof = balance_delta = None
                    elif ledger_proof is not None:
                        from ..state_machine import validate_refund_finality
                        validate_refund_finality(
                            cancelled_proof.to_cancellation_proof(), ledger_proof.to_ledger_refund_confirmation(),
                            bookmaker=self._bookmaker, ticket_id=resolved_tid, observed_at=now, received_at=now,
                            expected_refund_cents=fields["stake_cents"],
                        )
                    if cancelled_proof is not None:
                        require_clear_refund_view(scope, self._spec)
            except Exception as exc:
                # A partially read page cannot yield even a reusable receipt.
                cancelled_proof = ledger_proof = balance_delta = None
                warnings = (refund_error_code(exc),)
            if (
                cancelled_proof is not None
                or ledger_proof is not None
                or balance_delta is not None
            ):
                dual_proof = DualProofRefundObservation(
                    ticket_id=resolved_tid,
                    bookmaker=self._bookmaker,
                    ticket_id_cancelled_proof=cancelled_proof,
                    ledger_credit_proof=ledger_proof,
                    balance_delta_cents=balance_delta,
                    observed_at=now,
                )

        return TicketReceiptSnapshot(
            bookmaker=self._bookmaker,
            observed_at=now,
            ticket_id=resolved_tid,
            status=fields["status"],
            match_text=fields["match_text"] or None,
            selection_text=fields["selection_text"] or None,
            odds=fields["odds"],
            stake_cents=fields["stake_cents"],
            offered_max_stake_cents=offered_max,
            stake_cap_banner=cap_banner,
            storno_state=storno_state,
            ticket_id_cancelled_proof=cancelled_proof,
            ledger_credit_proof=ledger_proof,
            dual_proof_refund=dual_proof,
            gate=gate,
            page_url=page_url,
            frame_origin=origin,
            selector_status=self._spec.provisional_selector_status,
            warnings=warnings,
        )

    # ------------------------------------------------------------------
    # Full read-only probe
    # ------------------------------------------------------------------

    def probe_readonly_page(
        self,
        page: Any,
        *,
        ticket_id: Optional[str] = None,
        response_meta: Any = None,
        observed_at: Optional[float] = None,
    ) -> ReadOnlyProbeReport:
        now = float(observed_at) if observed_at is not None else time.time()
        page_url = sanitize_text(_safe_url(page))
        page_title = sanitize_text(_safe_title(page))
        scope, origin, gate = self._resolve_scope(page, response_meta=response_meta, observed_at=now)
        meta_dict: dict[str, Any] = {
            "betslip_selector_status": self._spec.betslip_selector_status,
            "provisional_selector_status": self._spec.provisional_selector_status,
        }
        if isinstance(response_meta, Mapping):
            subframe_errs = response_meta.get("subframe_loading_errors")
            if isinstance(subframe_errs, Sequence) and not isinstance(subframe_errs, (str, bytes)) and subframe_errs:
                meta_dict["subframe_loading_errors"] = [
                    sanitize_text(str(item)) for item in list(subframe_errs)[:10]
                ]
            blocked_reason = response_meta.get("blocked_reason")
            if isinstance(blocked_reason, str) and blocked_reason.strip():
                meta_dict["blocked_reason"] = sanitize_text(blocked_reason.strip())

        if gate.blocked or scope is None:
            return ReadOnlyProbeReport(
                bookmaker=self._bookmaker,
                page_url=page_url,
                observed_at=now,
                readonly_mode=True,
                gate=gate,
                frame_origin=origin,
                page_title=page_title,
                warnings=(f"blocked:{gate.kind.value}",),
                metadata=meta_dict,
            )

        betslip = self.inspect_betslip(page, response_meta=response_meta, observed_at=now)
        open_tickets = self.inspect_open_tickets(page, response_meta=response_meta, observed_at=now)
        receipt = self.inspect_ticket_receipt(
            page, ticket_id=ticket_id, response_meta=response_meta, observed_at=now
        )
        storno_state = (
            receipt.storno_state
            if receipt.ticket_id is not None
            else self.detect_storno_button_state(
                page, ticket_id=ticket_id, response_meta=response_meta, observed_at=now
            )
        )
        cap_banner = (
            betslip.stake_cap_banner
            if betslip.stake_cap_banner.detected
            else receipt.stake_cap_banner
        )
        all_warnings = tuple(
            dict.fromkeys((*betslip.warnings, *open_tickets.warnings, *receipt.warnings))
        )
        return ReadOnlyProbeReport(
            bookmaker=self._bookmaker,
            page_url=page_url,
            observed_at=now,
            readonly_mode=True,
            gate=gate,
            betslip=betslip,
            open_tickets=open_tickets,
            ticket_receipt=receipt,
            storno_state=storno_state,
            stake_cap_banner=cap_banner,
            frame_origin=origin,
            page_title=page_title,
            warnings=all_warnings,
            metadata=meta_dict,
        )


__all__ = [
    "BaseReadOnlyReader",
    "BookmakerReadOnlyReader",
    "normalize_origin",
]
