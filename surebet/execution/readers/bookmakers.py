"""Concrete strictly READ-ONLY readers for all 7 canonical Phase B bookmakers.

Bookmakers:
- ``FortunaReadOnlyReader`` (FortunaSK)
- ``NikeReadOnlyReader`` (NikeSK)
- ``TiposReadOnlyReader`` (Tipos — Betsys)
- ``SynottipReadOnlyReader`` (Synottip — Betsys, phone-only storno)
- ``TipsportReadOnlyReader`` (TipsportSK)
- ``StakeReadOnlyReader`` (Stake — odds-only ``betslip-odds-payout``, jurisdiction-blocked storno)
- ``MonacoBetReadOnlyReader`` (MonacoBetSK — DualSoft exact-origin cross-origin iframe)
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Any, Optional

from .base import (
    BaseReadOnlyReader,
    _extract_odds_from_lines,
    _first_text,
    _safe_attr,
    _safe_count,
    _safe_inner_text,
)
from .models import BetslipSelection, parse_odds_decimal
from .selectors import MONACOBET_ALLOWED_FRAME_ORIGINS


class FortunaReadOnlyReader(BaseReadOnlyReader):
    """Strictly read-only reader for FortunaSK (verified R18 betslip + provisional post-bet)."""

    BOOKMAKER = "FortunaSK"

    def _parse_betslip_leg(self, leg_locator: Any) -> BetslipSelection:
        base_sel = super()._parse_betslip_leg(leg_locator)
        sel_id = base_sel.selection_id
        if not sel_id and _safe_count(leg_locator, "[data-selection-id]") > 0:
            sel_id = _safe_attr(leg_locator.locator("[data-selection-id]").first, "data-selection-id")
        if sel_id == base_sel.selection_id:
            return base_sel
        return BetslipSelection(
            match_text=base_sel.match_text,
            selection_text=base_sel.selection_text,
            live_odds=base_sel.live_odds,
            selection_id=sel_id,
            suspended=base_sel.suspended,
            raw_odds_text=base_sel.raw_odds_text,
        )


class NikeReadOnlyReader(BaseReadOnlyReader):
    """Strictly read-only reader for NikeSK (verified R18 ``[data-atid="ts-pick-view"]``)."""

    BOOKMAKER = "NikeSK"

    def _parse_betslip_leg(self, leg_locator: Any) -> BetslipSelection:
        sel_id = _safe_attr(leg_locator, "data-selection-id") or _safe_attr(leg_locator, "id")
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
        # NikeSK 5-line layout in tools/prefill.js: [match, market+selection, comp, ..., odds]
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
        return BetslipSelection(
            match_text=match_text,
            selection_text=selection_text,
            live_odds=live_odds,
            selection_id=sel_id,
            suspended=suspended,
            raw_odds_text=raw_odds_text,
        )


class _BetsysReadOnlyReader(BaseReadOnlyReader):
    """Shared strictly read-only Betsys betslip parser for Tipos and Synottip."""

    def _parse_betslip_leg(self, leg_locator: Any) -> BetslipSelection:
        sel_id = (
            _safe_attr(leg_locator, "data-selection-id")
            or _safe_attr(leg_locator, "data-odd-key")
            or _safe_attr(leg_locator, "id")
        )
        match_text = _first_text(leg_locator, self._spec.betslip_match) or ""
        selection_text = _first_text(leg_locator, self._spec.betslip_selection) or ""
        raw_odds_text = _first_text(leg_locator, self._spec.betslip_odds)
        live_odds: Optional[Decimal] = parse_odds_decimal(raw_odds_text) if raw_odds_text else None
        if live_odds is None:
            odds_attr = _safe_attr(leg_locator, "data-odds")
            if odds_attr:
                live_odds = parse_odds_decimal(odds_attr)
                raw_odds_text = raw_odds_text or odds_attr

        if not match_text or not selection_text or live_odds is None:
            lines = [ln.strip() for ln in _safe_inner_text(leg_locator).splitlines() if ln.strip()]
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
        return BetslipSelection(
            match_text=match_text,
            selection_text=selection_text,
            live_odds=live_odds,
            selection_id=sel_id,
            suspended=suspended,
            raw_odds_text=raw_odds_text,
        )


class TiposReadOnlyReader(_BetsysReadOnlyReader):
    """Strictly read-only reader for Tipos (Betsys DOM, 60s verified online storno)."""

    BOOKMAKER = "Tipos"


class SynottipReadOnlyReader(_BetsysReadOnlyReader):
    """Strictly read-only reader for Synottip (Betsys DOM, phone-only storno)."""

    BOOKMAKER = "Synottip"


class TipsportReadOnlyReader(BaseReadOnlyReader):
    """Strictly read-only reader for TipsportSK (parses ``oppRow||{sid}||{mid}||{price}||{fid}``)."""

    BOOKMAKER = "TipsportSK"

    def _parse_betslip_leg(self, leg_locator: Any) -> BetslipSelection:
        atid = _safe_attr(leg_locator, "data-atid") or ""
        seg = atid.split("||") if atid else []
        atid_sid: Optional[str] = None
        atid_price_raw: Optional[str] = None
        if len(seg) >= 5 and seg[0] == "oppRow":
            atid_sid = seg[1].strip() or None
            atid_price_raw = seg[3].strip() or None

        sel_id = atid_sid or _safe_attr(leg_locator, "data-selection-id") or _safe_attr(leg_locator, "id")
        match_text = _first_text(leg_locator, self._spec.betslip_match) or ""
        selection_text = _first_text(leg_locator, self._spec.betslip_selection) or ""
        raw_odds_text = _first_text(leg_locator, self._spec.betslip_odds)
        live_odds: Optional[Decimal] = parse_odds_decimal(raw_odds_text) if raw_odds_text else None
        if live_odds is None and atid_price_raw:
            live_odds = parse_odds_decimal(atid_price_raw)
            if live_odds is not None:
                raw_odds_text = atid_price_raw

        lines = [ln.strip() for ln in _safe_inner_text(leg_locator).splitlines() if ln.strip()]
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
        return BetslipSelection(
            match_text=match_text,
            selection_text=selection_text,
            live_odds=live_odds,
            selection_id=sel_id,
            suspended=suspended,
            raw_odds_text=raw_odds_text,
        )


class StakeReadOnlyReader(BaseReadOnlyReader):
    """Strictly read-only reader for Stake.

    Per R18 / AG-PREFILL-M7 (#13), ``[data-testid="betslip-odds-payout"]`` holds **odds only**
    (NEVER payout!). Potential payout is read strictly from separate provisional selectors.
    """

    BOOKMAKER = "Stake"

    def _read_betslip_count(self, scope: Any) -> Optional[int]:
        for sel in self._spec.betslip_count:
            if _safe_count(scope, sel) <= 0:
                continue
            txt = _safe_inner_text(scope.locator(sel).first)
            m = re.search(r"\b([0-9]+)\b", txt)
            if m:
                return int(m.group(1))
        return None

    def _extract_betslip_selections(self, scope: Any) -> tuple[list[BetslipSelection], list[str]]:
        warnings: list[str] = []
        selections: list[BetslipSelection] = []

        # 1. Prefer structured betslip row wrappers if present.
        for row_sel in ('[data-testid="betslip-bet"]', '[data-testid="betslip-item"]'):
            cnt = _safe_count(scope, row_sel)
            if cnt <= 0:
                continue
            loc = scope.locator(row_sel)
            for i in range(min(cnt, 50)):
                selections.append(self._parse_betslip_leg(loc.nth(i)))
            break

        # 2. Fallback to bare [data-testid="betslip-odds-payout"] nodes (odds-only element).
        if not selections:
            odds_sel = '[data-testid="betslip-odds-payout"]'
            cnt = _safe_count(scope, odds_sel)
            if cnt > 0:
                loc = scope.locator(odds_sel)
                fallback_match = _first_text(scope, self._spec.betslip_match) or ""
                fallback_selection = _first_text(scope, self._spec.betslip_selection) or ""
                for i in range(min(cnt, 50)):
                    node = loc.nth(i)
                    parsed = self._parse_betslip_leg(node)
                    match_txt = parsed.match_text
                    sel_txt = parsed.selection_text
                    # If the odds-payout node contained only the odds number, pull match/selection from slip context.
                    if parsed.raw_odds_text and match_txt == parsed.raw_odds_text:
                        match_txt = fallback_match
                    if not match_txt:
                        match_txt = fallback_match
                    if not sel_txt:
                        sel_txt = fallback_selection
                    selections.append(
                        BetslipSelection(
                            match_text=match_txt,
                            selection_text=sel_txt,
                            live_odds=parsed.live_odds,
                            selection_id=parsed.selection_id,
                            suspended=parsed.suspended,
                            raw_odds_text=parsed.raw_odds_text,
                        )
                    )

        slip_count = self._read_betslip_count(scope)
        if slip_count is not None and slip_count > 0 and not selections:
            warnings.append(f"stake_betslip_count_nonzero_without_legs:{slip_count}")
        return selections, warnings

    def _check_betslip_empty(self, scope: Any, selections: Sequence[BetslipSelection]) -> bool:
        if selections:
            return False
        slip_count = self._read_betslip_count(scope)
        if slip_count is not None:
            return slip_count == 0
        for sel in self._spec.betslip_remove_marker:
            if _safe_count(scope, sel) > 0:
                return False
        return super()._check_betslip_empty(scope, selections)


class MonacoBetReadOnlyReader(BaseReadOnlyReader):
    """Strictly read-only reader for MonacoBetSK (DualSoft cross-origin iframe).

    Fail-closed on iframe origin mismatch (``FRAME_MISSING``) or duplicate matching
    frames (``FRAME_AMBIGUOUS``). Default allowlist: ``('https://ibet-monaco.dualsoft.bet',)``.
    """

    BOOKMAKER = "MonacoBetSK"

    def __init__(
        self,
        *,
        allowed_frame_origins: Optional[Sequence[str]] = None,
    ) -> None:
        origins = (
            allowed_frame_origins
            if allowed_frame_origins is not None
            else MONACOBET_ALLOWED_FRAME_ORIGINS
        )
        super().__init__(bookmaker="MonacoBetSK", allowed_frame_origins=origins)


BOOKMAKER_READER_CLASSES: dict[str, type[BaseReadOnlyReader]] = {
    "FortunaSK": FortunaReadOnlyReader,
    "NikeSK": NikeReadOnlyReader,
    "Tipos": TiposReadOnlyReader,
    "Synottip": SynottipReadOnlyReader,
    "TipsportSK": TipsportReadOnlyReader,
    "Stake": StakeReadOnlyReader,
    "MonacoBetSK": MonacoBetReadOnlyReader,
}

__all__ = [
    "BOOKMAKER_READER_CLASSES",
    "FortunaReadOnlyReader",
    "MonacoBetReadOnlyReader",
    "NikeReadOnlyReader",
    "StakeReadOnlyReader",
    "SynottipReadOnlyReader",
    "TiposReadOnlyReader",
    "TipsportReadOnlyReader",
]
