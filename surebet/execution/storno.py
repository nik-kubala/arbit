"""R16 bookmaker storno matrix, deterministic leg ordering, and storno window checks.

Matches the repository contract in ``surebet/inspector/static/assisted.js`` and
``docs/ARCHITECTURE.md`` (R16). Pure Python stdlib only, 100% offline.
"""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

CANONICAL_BOOKMAKERS: tuple[str, ...] = (
    "FortunaSK",
    "NikeSK",
    "Tipos",
    "TipsportSK",
    "MonacoBetSK",
    "Synottip",
    "Stake",
)

VERIFIED_ONLINE_CANCELLABLE: frozenset[str] = frozenset(
    {"FortunaSK", "NikeSK", "Tipos", "TipsportSK", "MonacoBetSK"}
)

_BOOKMAKER_ALIASES: dict[str, str] = {
    "fortuna": "FortunaSK",
    "fortunask": "FortunaSK",
    "nike": "NikeSK",
    "nikesk": "NikeSK",
    "tipos": "Tipos",
    "etipos": "Tipos",
    "tipsport": "TipsportSK",
    "tipsportsk": "TipsportSK",
    "monacobet": "MonacoBetSK",
    "monacobetsk": "MonacoBetSK",
    "synottip": "Synottip",
    "stake": "Stake",
}


@dataclass(frozen=True)
class StornoRule:
    """Exact R16 storno specification for a bookmaker."""

    bookmaker: str
    rank: int
    online: str  # "verified" | "unavailable" | "unverified"
    window_minutes: int | None
    window_seconds: int | None
    min_window_seconds: int | None
    online_conditional: bool
    phone_only: bool
    jurisdiction_blocked: bool
    conditions: str
    cashout: str
    sources: tuple[str, ...]

    @property
    def is_verified_online_cancellable(self) -> bool:
        return (
            self.online == "verified"
            and not self.phone_only
            and not self.jurisdiction_blocked
            and self.rank <= 4
        )


STORNO_MATRIX: dict[str, StornoRule] = {
    "FortunaSK": StornoRule(
        bookmaker="FortunaSK",
        rank=1,
        online="verified",
        window_minutes=10,
        window_seconds=600,
        min_window_seconds=None,
        online_conditional=False,
        phone_only=False,
        jurisdiction_blocked=False,
        conditions=(
            "Do 10 min od prijatia len pri aktivácii, nie LIVE ani Zatvorenie "
            "Príležitosti. Pred štartom skontrolovať dostupnosť; zákaz zneužitia. "
            "Telefonické storno nedoložené."
        ),
        cashout="Len dohodou; nie počas dostupného storna.",
        sources=(
            "https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6",
            "https://account.ifortuna.sk/library/legal/VOP_Fortuna_vz.1.pdf",
        ),
    ),
    "NikeSK": StornoRule(
        bookmaker="NikeSK",
        rank=2,
        online="verified",
        window_minutes=5,
        window_seconds=300,
        min_window_seconds=None,
        online_conditional=False,
        phone_only=False,
        jurisdiction_blocked=False,
        conditions=(
            "Aplikácia do 5 min od uzavretia; bez LIVE, pred skutočným aj plánovaným "
            "štartom prvého tipu. Nezneužívať. SMS/MMS osobitne, telefonické storno "
            "webového tiketu nedoložené."
        ),
        cashout="Ponuka nižšej výhry; prijatím zaniká pôvodná výhra aj prípadné vrátenie.",
        sources=(
            "https://prod-static.nike.sk/nike/cms_uploads/7cf15d42_herny_plan_nike_2026.pdf",
            "https://prod-static.nike.sk/nike/cms_uploads/Zavazne_podmienky_2026_01_07_SVK.pdf",
        ),
    ),
    "Tipos": StornoRule(
        bookmaker="Tipos",
        rank=3,
        online="verified",
        window_minutes=1,
        window_seconds=60,
        min_window_seconds=None,
        online_conditional=False,
        phone_only=False,
        jurisdiction_blocked=False,
        conditions=(
            "Detail e-tiketu: štandard 60 s od uzavretia, zmeniteľný. Rozhoduje termín "
            "e-tiketu, najviac do konca príjmu (spravidla štart). Bez LIVE aj zmiešaného "
            "a virtuálnych športov. Telefón nedoložený."
        ),
        cashout="Voliteľný „predaj“ až keď storno nie je možné; nie refund.",
        sources=(
            "https://hp.etipos.sk/Media/Stranky/HernePlany/HernyPlanKS2026v2.pdf",
            "https://hp.etipos.sk/Media/Stranky/HernePlany/HernyPlanKS2026_dodatok01.pdf",
            "https://moj.etipos.sk/dokumenty/vseobecne-podmienky",
        ),
    ),
    "TipsportSK": StornoRule(
        bookmaker="TipsportSK",
        rank=4,
        online="verified",
        window_minutes=None,
        window_seconds=None,
        min_window_seconds=30,
        online_conditional=True,
        phone_only=False,
        jurisdiction_blocked=False,
        conditions=(
            "Pri aktivácii najmenej 30 s od prijatia, bez LIVE a zneužitia. "
            "Pred štartom overiť na tikete; koniec príjmu nie je výslovný deadline storna. "
            "Telefón len podpora."
        ),
        cashout="Dohoda, vylúčená pri dostupnom storne.",
        sources=(
            "https://minshara.tipsport.org/datafiles/herny-plan-kurzove-stavky-tssk-final-28112025-sk-1764280411.pdf",
            "https://minshara.tipsport.org/datafiles/vseobecne-podmienky-hazardnych-hier-tssk-od-682025-sk-1754460819.pdf",
        ),
    ),
    "MonacoBetSK": StornoRule(
        bookmaker="MonacoBetSK",
        rank=4,
        online="verified",
        window_minutes=None,
        window_seconds=None,
        min_window_seconds=30,
        online_conditional=True,
        phone_only=False,
        jurisdiction_blocked=False,
        conditions=(
            "Ak aktivované, najmenej 30 s od prijatia, aj kratšie pri konci príjmu či "
            "rozohraní. Bez nároku, bez LIVE aj kombinácií s LIVE. Telefonické storno "
            "nedoložené."
        ),
        cashout="Len ak ponúknuté, nie pri možnosti storna, prehratej alebo neponúkanej príležitosti.",
        sources=(
            "https://info.monacobet.sk/wp-content/uploads/2026/05/PERIX_Herny-plan_kurzove-stavky_URHH2026_23022026_cista-verzia.pdf",
            "https://info.monacobet.sk/wp-content/uploads/2026/11/PERIX_Dodatok-c.2_Kurzove-stavky_30102026-doplnene.pdf",
            "https://info.monacobet.sk/herny-plan/",
            "https://info.monacobet.sk/wp-content/uploads/2026/06/Dodatok-c.-1-k-hernemu-planu.pdf",
        ),
    ),
    "Synottip": StornoRule(
        bookmaker="Synottip",
        rank=5,
        online="unavailable",
        window_minutes=None,
        window_seconds=None,
        min_window_seconds=None,
        online_conditional=False,
        phone_only=True,
        jurisdiction_blocked=False,
        conditions=(
            "Len telefonická žiadosť na zákaznícku linku, najmenej 10 min od prijatia, "
            "ak do štartu zostáva aspoň 10 min. Nie LIVE, zákaz zneužitia."
        ),
        cashout="Internetová dohoda, nie počas dostupného storna.",
        sources=(
            "https://www.synottip.sk/herny-plan",
            "https://ulozto.synotict.com/index.php/s/6QHzSLgckapSoaP",
            "https://www.synottip.sk/ContentManagementData/VOP.pdf",
            "https://www.synottip.sk/kontakty",
        ),
    ),
    "Stake": StornoRule(
        bookmaker="Stake",
        rank=6,
        online="unavailable",
        window_minutes=None,
        window_seconds=None,
        min_window_seconds=None,
        online_conditional=False,
        phone_only=False,
        jurisdiction_blocked=True,
        conditions=(
            "Hráč prijatú stávku nezruší ani pred štartom, ani telefonicky. "
            "Edit Bet nie je storno. Slovensko je medzi zakázanými jurisdikciami."
        ),
        cashout="Len vybrané Singles/Multi, nie Same Game Multi; oneskorenie, nedostupné pri suspendovaní.",
        sources=(
            "https://stake.com/policies/terms",
            "https://stake.com/policies/sportsbook",
        ),
    ),
}


def canonical_bookmaker(bookmaker: str) -> str:
    """Normalize known bookmaker aliases to canonical R16 names; unknowns stay untouched."""
    if not isinstance(bookmaker, str):
        raise TypeError("bookmaker must be a string")
    cleaned = bookmaker.strip()
    if not cleaned:
        raise ValueError("bookmaker must be non-empty")
    return _BOOKMAKER_ALIASES.get(cleaned.lower(), cleaned)


def get_storno_rule(bookmaker: str) -> StornoRule:
    """Return exact R16 storno rule, or an unverified rank-99 fallback for unknown books."""
    canonical = canonical_bookmaker(bookmaker)
    rule = STORNO_MATRIX.get(canonical)
    if rule is not None:
        return rule
    return StornoRule(
        bookmaker=canonical,
        rank=99,
        online="unverified",
        window_minutes=None,
        window_seconds=None,
        min_window_seconds=None,
        online_conditional=False,
        phone_only=False,
        jurisdiction_blocked=False,
        conditions="Neoverené",
        cashout="",
        sources=(),
    )


def _extract_field(leg: Any, key: str, default: Any = None) -> Any:
    if isinstance(leg, Mapping):
        return leg.get(key, default)
    return getattr(leg, key, default)


@dataclass(frozen=True)
class OrderedLeg:
    """Leg annotated with deterministic R16 storno execution ordering."""

    leg: Any
    bookmaker: str
    canonical_bookmaker: str
    original_index: int
    order: int
    rule: StornoRule
    effective_rank: int
    is_verified_online_cancellable: bool
    instruction: str


def _leg_instruction(canonical: str, rule: StornoRule, position_index: int, verified_online: bool) -> str:
    if canonical == "Stake":
        return "Nepodávať zo SR · bez storna"
    prefix = "1. najprv" if position_index == 0 else f"{position_index + 1}. až po prijatí {position_index}. nohy"
    if verified_online:
        suffix = "podmienené online storno"
    elif canonical == "Synottip" or rule.phone_only:
        suffix = "iba telefonická žiadosť"
    else:
        suffix = "storno neoverené"
    return f"{prefix} — {suffix}"


def select_leg_order(
    legs: Sequence[Any],
    *,
    require_verified_leg1: bool = False,
) -> tuple[OrderedLeg, ...]:
    """Order execution legs deterministically by R16 storno rank.

    Guarantees non-cancellable bookmakers (``Synottip``, ``Stake``, or unverified)
    are NEVER selected as Leg 1 when a verified online-cancellable bookmaker
    (``FortunaSK``, ``NikeSK``, ``Tipos``, ``TipsportSK``, ``MonacoBetSK``)
    is a paired leg.

    Tie-breaking follows ``assisted.js``: ``(effective_rank, canonical_bookmaker, original_index)``.
    """
    if isinstance(legs, (str, bytes)) or not isinstance(legs, Sequence) or not legs:
        raise ValueError("legs must be a non-empty sequence")

    candidates: list[tuple[int, str, int, str, Any, StornoRule, bool]] = []
    for idx, leg in enumerate(legs):
        raw_book = _extract_field(leg, "bookmaker")
        if not isinstance(raw_book, str) or not raw_book.strip():
            raise ValueError(f"leg[{idx}] missing non-empty bookmaker")
        canonical = canonical_bookmaker(raw_book)
        rule = get_storno_rule(canonical)

        explicit_verified = _extract_field(leg, "storno_verified", True)
        explicit_activated = _extract_field(leg, "storno_activated", True)
        is_live = bool(_extract_field(leg, "is_live", False))

        verified_online = (
            rule.is_verified_online_cancellable
            and bool(explicit_verified)
            and bool(explicit_activated)
            and not is_live
        )

        if not explicit_verified or is_live:
            effective_rank = 99
        elif rule.online_conditional and not explicit_activated:
            # Conditional online storno explicitly unavailable for this leg: never rank ahead of active online storno.
            effective_rank = 50
        else:
            effective_rank = rule.rank

        candidates.append((effective_rank, canonical, idx, raw_book.strip(), leg, rule, verified_online))

    candidates.sort(key=lambda item: (item[0], item[1], item[2]))

    if require_verified_leg1 and not candidates[0][6]:
        raise ValueError(
            f"Leg 1 ({candidates[0][1]}) does not have verified online storno capability"
        )

    ordered: list[OrderedLeg] = []
    for pos, (eff_rank, canonical, orig_idx, raw_book, leg, rule, verified_online) in enumerate(candidates):
        ordered.append(
            OrderedLeg(
                leg=leg,
                bookmaker=raw_book,
                canonical_bookmaker=canonical,
                original_index=orig_idx,
                order=pos + 1,
                rule=rule,
                effective_rank=eff_rank,
                is_verified_online_cancellable=verified_online,
                instruction=_leg_instruction(canonical, rule, pos, verified_online),
            )
        )
    return tuple(ordered)


@dataclass(frozen=True)
class StornoWindowStatus:
    """Evaluation of whether online storno on Leg 1 is still valid at ``now_ts``."""

    eligible: bool
    bookmaker: str
    canonical_bookmaker: str
    reason: str | None
    remaining_sec: float | None
    deadline_at: float | None
    rule: StornoRule


def evaluate_storno_window(
    bookmaker: str,
    accepted_at: float,
    now_ts: float,
    *,
    event_start_at: float | None = None,
    is_live: bool = False,
    storno_activated: bool | None = None,
    ticket_deadline_at: float | None = None,
    custom_window_sec: float | None = None,
    safety_margin_sec: float = 0.0,
) -> StornoWindowStatus:
    """Evaluate whether Leg 1's online storno window is open and safe at ``now_ts``."""
    canonical = canonical_bookmaker(bookmaker)
    rule = get_storno_rule(canonical)

    if is_live:
        return StornoWindowStatus(False, bookmaker, canonical, "live_storno_unavailable", 0.0, None, rule)
    if rule.jurisdiction_blocked:
        return StornoWindowStatus(False, bookmaker, canonical, "jurisdiction_blocked_no_storno", 0.0, None, rule)
    if rule.phone_only:
        return StornoWindowStatus(False, bookmaker, canonical, "phone_only_online_unavailable", 0.0, None, rule)
    if rule.online != "verified":
        return StornoWindowStatus(False, bookmaker, canonical, "storno_unverified", 0.0, None, rule)
    if rule.online_conditional and storno_activated is False:
        return StornoWindowStatus(False, bookmaker, canonical, "conditional_storno_not_activated", 0.0, None, rule)

    if (
        isinstance(accepted_at, bool)
        or isinstance(now_ts, bool)
        or not isinstance(accepted_at, (int, float))
        or not isinstance(now_ts, (int, float))
        or not math.isfinite(accepted_at)
        or not math.isfinite(now_ts)
        or now_ts < accepted_at
    ):
        return StornoWindowStatus(False, bookmaker, canonical, "invalid_timestamps", None, None, rule)

    if isinstance(safety_margin_sec, bool) or not isinstance(safety_margin_sec, (int, float)) or not math.isfinite(safety_margin_sec) or safety_margin_sec < 0:
        return StornoWindowStatus(False, bookmaker, canonical, "invalid_safety_margin", None, None, rule)

    if event_start_at is not None:
        if isinstance(event_start_at, bool) or not isinstance(event_start_at, (int, float)) or not math.isfinite(event_start_at):
            return StornoWindowStatus(False, bookmaker, canonical, "invalid_event_start", None, None, rule)
        if now_ts >= event_start_at:
            return StornoWindowStatus(False, bookmaker, canonical, "event_already_started", 0.0, float(event_start_at), rule)

    if ticket_deadline_at is not None:
        if isinstance(ticket_deadline_at, bool) or not isinstance(ticket_deadline_at, (int, float)) or not math.isfinite(ticket_deadline_at):
            return StornoWindowStatus(False, bookmaker, canonical, "invalid_ticket_deadline", None, None, rule)
        deadline = float(ticket_deadline_at)
    elif custom_window_sec is not None:
        if isinstance(custom_window_sec, bool) or not isinstance(custom_window_sec, (int, float)) or not math.isfinite(custom_window_sec) or custom_window_sec <= 0:
            return StornoWindowStatus(False, bookmaker, canonical, "invalid_storno_window", None, None, rule)
        deadline = float(accepted_at) + float(custom_window_sec)
    elif rule.window_seconds is not None:
        deadline = float(accepted_at) + float(rule.window_seconds)
    elif rule.min_window_seconds is not None:
        deadline = float(accepted_at) + float(rule.min_window_seconds)
    else:
        return StornoWindowStatus(False, bookmaker, canonical, "storno_window_unknown", None, None, rule)

    if event_start_at is not None:
        deadline = min(deadline, float(event_start_at))

    remaining = max(0.0, deadline - float(now_ts))
    if float(now_ts) + float(safety_margin_sec) > deadline:
        return StornoWindowStatus(False, bookmaker, canonical, "storno_window_expired", remaining, deadline, rule)
    return StornoWindowStatus(True, bookmaker, canonical, None, remaining, deadline, rule)
