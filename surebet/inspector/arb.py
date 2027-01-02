"""Ručne spúšťané vyhľadávanie arbitráží nad dátami inšpektora, voliteľne s porovnaním dvoch profilov párovania.

Používa zjednotený export, overenú identitu a tú istú publikačnú bránu ako scanner.
Rodiny stávkoviek dodáva len `hub.family` (register,
--family, súbor producentov); stávkovka bez jednoznačnej rodiny sa nezúčastní. Nič neodosiela, nestavia
tikety a neovplyvňuje produkčný scanner – beží len v procese inšpektora, kým ho používateľ nezastaví.

Dráha A počíta s produkčným profilom (surebet/match_profiles.py; ten istý číta scanner), dráha B s tieňovým
profilom, len keď je porovnanie zapnuté. Obe dostanú ten istý nemenný vstup (`Input`: exporty, register, čas) a
tú istú kontrolu po výpočte (`Check`: čas, register a snímka hubu); vlastné majú pamäte párovania, kandidátov,
životné cykly príležitostí a históriu. B beží až po A, len ak to dovolí stráž zdrojov (`compare.ShadowGuard`);
vynechaný vstup je zapísaný ako medzera. B nikdy nič nepublikuje ani nezapisuje do registra identít.
"""
from __future__ import annotations

import hashlib
import copy
import contextlib
import json
import logging
import math
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from itertools import combinations
from types import SimpleNamespace
from urllib.parse import urlencode

from .. import config, consistency, match_profiles, settlement
from ..settlement_tiers import completed_verdict, settlement_tiers
from ..owner_stake import total_stake
from ..arbitrage import alternative, classify_opportunities
from ..ingestion.contract import Fixture, OPEN
from ..ingestion import bridge, deeplink, freshness
from ..ingestion.contract import market_confirmed_at, selection_min_multiple, selection_stamp
from ..incremental import ArbMemo
from ..incremental_match import MatchMemo
from ..matcher import _denied_members, current_cohort, resolve_verified, verify_event_group
from ..match_store import MatchStore, evidence_snapshot
from ..models import ProvisionalGroup
from ..publication import native_fields, validate
from .incorrect_match_journal import IncorrectMatchJournal, IncorrectMatchJournalError
from ..notifier import market_label
from . import confidence
from .compare import Comparison, ShadowGuard, current_rss_mb, labels, profile_label, sb_sig, summarize
from .archive_writer import ArchiveMutationBlocked, ArchiveWriter
from .arb_history import (
    MIN_PREP_SAMPLES,
    SCAN_ABSENT_CAUSE,
    _fingerprint as _archive_fingerprint,
    group_key as _history_group_key,
)
from .freshness_ux import build_opportunity_freshness
from .fleet import STALE_SEC
from .hub import Hub, Snapshot
from .revalidator import ArbRevalidator, _leg_key, _num, _opp_fingerprint, _proof_matches
log = logging.getLogger("surebet.inspector")
_timing = log.getChild("timing")
if not _timing.hasHandlers():
    _timing.addHandler(logging.StreamHandler())
    _timing.setLevel(logging.INFO)
    _timing.propagate = False
SCAN_SEC = 0.5
HUB_WAKE_DEBOUNCE_SEC = 0.25
KEEP_INVALID_SEC = 600.0
KEEP_INVALID_MAX = 200
RUN_SAVE_SEC = 30.0
PROMOTE_MIN_INPUTS = 20
PROMOTE_MIN_COVERAGE = 0.5
STORE_KEY = {"A": "production", "B": "shadow"}
_MISSING = object()
_SEM_CACHE: dict = {}


@contextlib.contextmanager
def _alert_lock(lock, until, *, wait=True):
    """Share a single monotonic deadline across the dispatch lock waits."""
    remaining = until - time.monotonic()
    acquired = remaining > 0 and (lock.acquire(timeout=remaining) if wait else lock.acquire(blocking=False))
    try:
        yield acquired and time.monotonic() < until
    finally:
        if acquired:
            lock.release()


def _sem_dict(sem):
    if sem is None:
        return None
    cached = _SEM_CACHE.get(sem)
    if cached is None:
        cached = asdict(sem)
        _SEM_CACHE[sem] = cached
    return dict(cached)


def _clone_value(v):
    tv = type(v)
    if tv is dict:
        return {k: _clone_value(val) for k, val in v.items()}
    if tv is list:
        return [_clone_value(item) for item in v]
    if tv in (str, int, float, bool, bytes, tuple) or v is None:
        return v
    return copy.deepcopy(v)


def _clone_opp(opp: dict) -> dict:
    return {k: _clone_value(v) for k, v in opp.items()}


def _prematch_event_url(book: str, fx: Fixture) -> str | None:
    """Iba trasy doložené v SK klientoch, nikdy názvy z párovania ani ID štatistík."""
    if fx.live or fx.identity_conflict or fx.status != OPEN or not fx.sport_raw:
        return None
    fid = fx.id
    url = fx.url or fx.extra.get("event_url") or ""
    if not isinstance(url, str) or not isinstance(fid, str):
        return None
    if book == "FortunaSK":
        if (fx.extra.get("kind") == "PREMATCH" and re.fullmatch(r"ufo:mtch:[\w-]+", fid)
                and re.fullmatch(r"https://www\.ifortuna\.sk/stavkovanie/(?:[a-z0-9][a-z0-9-]*/){3}"
                                 r"[a-z0-9][a-z0-9-]*(?:\?filter=all&tab=offer)?", url)):
            return url.partition("?")[0] + "?filter=all&tab=offer"
        return None
    if book == "Stake":
        path, slug = fx.extra.get("tournament_path"), fx.refs.get("stake-slug")
        if (path and slug and fx.competition_id and fx.competition_id == fx.extra.get("tournament_id")
                and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", fid)
                and re.fullmatch(r"https://stake\.com/sports/(?:[a-z0-9_-]+/){3}[a-z0-9_-]+", url)
                and url == f"https://stake.com/sports/{fx.sport_raw}/{path}/{slug}"):
            return url
        return None
    if not re.fullmatch(r"[1-9][0-9]*", fid):
        return None
    if book == "TipsportSK":
        match = re.fullmatch(r"https://www\.tipsport\.sk/kurzy/zapas/[a-z0-9][a-z0-9-]*/([0-9]+)", url)
        return url if match and match[1] == fid else None
    if book == "NikeSK":
        target = f"https://www.nike.sk/tipovanie/zapas/{fid}"
        # Starší adaptér dodáva iba sekciu športu, nie zápas.
        if not url or url == target or re.fullmatch(r"https://www\.nike\.sk/tipovanie/[a-z0-9-]+", url):
            return target
    if book in ("Tipos", "Synottip"):
        # Klient číta CategoryId priamo zo zápasu; competition_id patrí uzlu stromu.
        category = fx.extra.get("category_id")
        if not isinstance(category, str) or not re.fullmatch(r"xx[0-9]+", category):
            return None
        host = "tipkurz.etipos.sk" if book == "Tipos" else "sport.synottip.sk"
        base = f"https://{host}/zapas/{fid}"
        target = f"{base}c{category}"
        if not url or url in (base, target):
            return target
    return None


def _prematch_link(book, fid, mid, sid, target, *, actionable=False):
    """Import jedného výberu iba z overeného cieľa; bežná navigácia nemení tiket."""
    params = {}
    if actionable and target and book == "FortunaSK":
        option = re.fullmatch(r"ufo:opt:([a-z0-9]+-[a-z0-9]+)-([a-z0-9]+)-[a-z0-9]+", sid)
        if option and fid == f"ufo:mtch:{option[1]}" and mid == f"ufo:mkt:{option[1]}-{option[2]}":
            params = {"productSelections": "PREMATCH-" + sid}
    elif (actionable and target and book == "NikeSK"
          and all(re.fullmatch(r"[1-9][0-9]{0,15}", x) and int(x) < 2**53 for x in (fid, mid, sid))):
        # Pri duplicitnom tipe má ID lokálnu príponu „/index“, nie jednoznačný selectionCode.
        params = {"betId": mid, "selectionCode": sid}
    slip = target + ("&" if "?" in target else "?") + urlencode(params) if params else None
    caps = deeplink.DeepLinkCapabilities(
        book, deeplink.DEFAULT_CAPABILITIES[book].allowed_domains, event_link=bool(target),
        prefill_betslip=bool(params), required_params=tuple(params),
        limitations=("market_link_unverified", "check_existing_slip") if params else
                    ("market_link_unverified", "prefill_betslip_unverified"))
    return deeplink.DeepLinkTarget(
        book, fid, mid, sid, event_url=target, betslip_url=slip, prefill_params=params, capabilities=caps,
        limitations=caps.limitations if target else ("event_url_unavailable",)).as_dict()


def _exact_leg_sets(row_legs, reval_legs, alloc_legs) -> tuple[dict, dict] | None:
    """Bijection row↔reval↔alloc po natívnom kľúči: sety kľúčov sa musia presne
    rovnať (duplicitný riadok/noha v ktorejkoľvek množine => None)."""
    if not row_legs or len(reval_legs or ()) != len(row_legs) or len(alloc_legs or ()) != len(row_legs):
        return None
    rk = [_leg_key(l, "fixture") for l in row_legs]
    if len(set(rk)) != len(rk) or any(not all(k) for k in rk):
        return None
    rd = {_leg_key(l, "fixture_id"): l for l in reval_legs}
    ad = {_leg_key(l, "fixture"): l for l in alloc_legs}
    if set(rd) != set(rk) or set(ad) != set(rk):
        return None
    return rd, ad


def _now_from_clock(search) -> float | None:
    clock = getattr(search, "_clock", None)
    try:
        now = _num(clock()) if callable(clock) else None
    except Exception:
        return None
    return now if now is not None and now > 0 else None

# Stabilný kontrakt konca (DurableHistory): `end_kind` odvodzuje PRODUCENT zo stabilnej
# príčiny v mieste terminácie — nikdy parsovaním slovenského `reason`.
_END_EXPIRED = {"identity_expired", "quote_stale", "native_stale", "started",
                "quote_expired", "over_age"}
# Len explicitné veto pred publikáciou / identity revocácia. Zmena ceny, vek
# alebo absencia v pohľade po aktívnej epizóde sú ended, nikdy rejected.
_END_REJECTED = {"now_invalid", "identity_unverified", "identity_group_unverified", "no_legs",
                 "event_invalid", "identity_conflict", "native_invalid", "native_missing",
                 "quote_provenance", "quote_not_merged", "leg_unquoted", "orientation_unverified",
                 "carrier_unverified", "continuity_broken", "missing_confirmed_at", "pending_recheck",
                 "family_changed", "cohort_conflict", "operator_incorrect_match"}
# Lokálne pozorované fakty aktuálneho pohľadu (stream/zápas/trh/výber nie sú
# práve pozorované) — ended, ale s vlastným stabilným kódom, nie plošné unknown.
_END_ENDED = {"native_unavailable", "stream_unavailable", "fixture_not_observed",
              "fixture_removed", "market_not_observed", "market_removed",
              "selection_not_observed", "selection_removed", "market_suspended",
              "selection_suspended", "confirmation_time_unavailable", SCAN_ABSENT_CAUSE, "below_threshold", "eligibility",
              "censored_close", "closed", "disappeared", "price_changed",
              "quote_price_changed"}
# Skutočné identity veto/expirácia: terminálny riadok vtedy identity_verified=False.
# Bežný koniec (cena/vek/zmiznutie z pohľadu) overenú identitu NEruší.
_IDENTITY_REVOKE = {"operator_incorrect_match", "family_changed", "cohort_conflict",
                    "identity_expired", "identity_unverified", "identity_group_unverified",
                    "identity_conflict", "orientation_unverified", "carrier_unverified",
                    "native_conflict", "native_header", "continuity_changed",
                    "continuity_unverified"}


def _end_kind_for_cause(cause: str | None) -> str:
    c = str(cause or "").removeprefix("blocked:")
    if c in _END_EXPIRED or c.endswith("_stale") or c.endswith("_expired"):
        return "expired"
    if c in _END_ENDED:
        return "ended"
    if c in _END_REJECTED or c.startswith("native_") or c.startswith("leg_") \
            or c.startswith("identity_") and c != "identity_expired":
        return "rejected"
    return "ended"


def _identity_revoked(cause: str | None) -> bool:
    """True len pri skutočnom identity veto/expirácii/revokácii operátora."""
    c = str(cause or "").removeprefix("blocked:")
    return c in _IDENTITY_REVOKE or c.startswith("identity_") \
        or c in ("native_conflict", "native_header")


# ------------------------------------------------------------------ 3-tier feasibility & storno order

STORNO_RULES: dict[str, dict] = {
    "FortunaSK": {
        "online": "verified",
        "minutes": 10,
        "rank": 1,
        "conditions": (
            "Do 10 min od prijatia len pri aktivácii, nie LIVE ani Zatvorenie Príležitosti. "
            "Pred štartom skontrolovať dostupnosť; zákaz zneužitia. Telefonické storno nedoložené."
        ),
        "jurisdiction_blocked": False,
    },
    "NikeSK": {
        "online": "verified",
        "minutes": 5,
        "rank": 2,
        "conditions": (
            "Aplikácia do 5 min od uzavretia; bez LIVE, pred skutočným aj plánovaným štartom "
            "prvého tipu. Nezneužívať. SMS/MMS osobitne, telefonické storno webového tiketu nedoložené."
        ),
        "jurisdiction_blocked": False,
    },
    "Tipos": {
        "online": "verified",
        "minutes": 1,
        "rank": 3,
        "conditions": (
            "Detail e-tiketu: štandard 60 s od uzavretia, zmeniteľný. Rozhoduje termín e-tiketu, "
            "najviac do konca príjmu (spravidla štart). Bez LIVE aj zmiešaného a virtuálnych športov. "
            "Telefón nedoložený."
        ),
        "jurisdiction_blocked": False,
    },
    "TipsportSK": {
        "online": "verified",
        "minutes": None,
        "rank": 4,
        "conditions": (
            "Pri aktivácii najmenej 30 s od prijatia, bez LIVE a zneužitia. Pred štartom overiť na "
            "tikete; koniec príjmu nie je výslovný deadline storna. Telefón len podpora."
        ),
        "jurisdiction_blocked": False,
    },
    "MonacoBetSK": {
        "online": "verified",
        "minutes": None,
        "rank": 4,
        "conditions": (
            "Ak aktivované, najmenej 30 s od prijatia, aj kratšie pri konci príjmu či rozohraní. "
            "Bez nároku, bez LIVE aj kombinácií s LIVE. Telefonické storno nedoložené."
        ),
        "jurisdiction_blocked": False,
    },
    "Synottip": {
        "online": "unavailable",
        "minutes": None,
        "rank": 5,
        "conditions": (
            "Len telefonická žiadosť na zákaznícku linku, najmenej 10 min od prijatia, ak do štartu "
            "zostáva aspoň 10 min. Nie LIVE, zákaz zneužitia."
        ),
        "jurisdiction_blocked": False,
    },
    "Stake": {
        "online": "unavailable",
        "minutes": None,
        "rank": 6,
        "conditions": (
            "Hráč prijatú stávku nezruší ani pred štartom, ani telefonicky. Edit Bet nie je storno. "
            "Slovensko je medzi zakázanými jurisdikciami."
        ),
        "jurisdiction_blocked": True,
    },
}

_CANONICAL_BOOKS = frozenset({"FortunaSK", "NikeSK", "Tipos", "Synottip", "TipsportSK", "Stake"})


def recommend_storno_order(legs: list[dict]) -> list[dict]:
    """Recommend 1st / 2nd / ... leg order based on verified storno policy (parity with assisted.js)."""
    indexed = []
    for idx, leg in enumerate(legs or ()):
        bk = str(leg.get("bookmaker") or "")
        rule = STORNO_RULES.get(bk) or {}
        rank = int(rule.get("rank", 99))
        indexed.append((rank, bk, idx, leg, rule))
    indexed.sort(key=lambda t: (t[0], t[1], t[2]))
    out = []
    for pos, (rank, bk, idx, leg, rule) in enumerate(indexed):
        online = str(rule.get("online") or "unverified")
        minutes = rule.get("minutes")
        jur_blocked = bool(rule.get("jurisdiction_blocked", False))
        role_label = f"{pos + 1}. noha (najprv)" if pos == 0 else f"{pos + 1}. noha (až po prijatí {pos}. nohy)"
        if bk == "Stake":
            instruction = "Nepodávať zo SR · bez storna"
        else:
            step_txt = "najprv" if pos == 0 else f"až po prijatí {pos}. nohy"
            storno_txt = (
                "podmienené online storno" if online == "verified"
                else "iba telefonická žiadosť" if bk == "Synottip"
                else "storno neoverené"
            )
            instruction = f"{pos + 1}. {step_txt} — {storno_txt}"
        out.append({
            "order": pos + 1,
            "leg_index": idx,
            "bookmaker": bk,
            "outcome": leg.get("outcome"),
            "price": leg.get("price"),
            "storno_online": online,
            "storno_minutes": minutes,
            "storno_rank": rank,
            "role_label": role_label,
            "instruction": instruction,
            "storno_conditions": rule.get("conditions") or "Neoverené",
            "jurisdiction_blocked": jur_blocked,
        })
    return out


def _fallback_market_family(market_key: str | None) -> str:
    mk = str(market_key or "").strip().lower()
    if not mk:
        return "Other"
    if "h2h" in mk or mk == "1x2" or "moneyline" in mk:
        return "1X2/Moneyline"
    if mk.endswith("dc") or "_dc" in mk or mk == "dc":
        return "Double Chance"
    if mk.endswith("dnb") or "_dnb" in mk or mk == "dnb":
        return "Draw No Bet"
    if "btts" in mk:
        return "BTTS"
    if "totals" in mk or "total" in mk or "over_under" in mk:
        return "Totals"
    if mk.startswith(("ah_", "eh_")) or "_ah_" in mk or "_eh_" in mk or "handicap" in mk:
        return "Handicap"
    return "Other"


def _opportunity_support(legs: list[dict], sport: str | None, market_key: str | None, *,
                         support_module=None) -> dict:
    """Query shared versioned prefill_support module; honest conservative fallback if unavailable."""
    mod = support_module
    if mod is None:
        try:
            from . import prefill_support as _ps
            mod = _ps
        except Exception:
            mod = None
    if mod is not None and callable(getattr(mod, "summarize_opportunity_support", None)):
        try:
            res = mod.summarize_opportunity_support(legs, sport=sport, market_key=market_key)
            if isinstance(res, dict):
                return {
                    "matrix_version": res.get("matrix_version"),
                    "level": str(res.get("level") or "unsupported"),
                    "all_open": bool(res.get("all_open")),
                    "all_prefill": bool(res.get("all_prefill")),
                    "all_hud_verify": bool(res.get("all_hud_verify")),
                    "legs": list(res.get("legs") or ()),
                }
        except Exception:
            log.debug("prefill_support lookup zlyhal", exc_info=True)
    # Conservative fallback before prefill_support module is present.
    mf = _fallback_market_family(market_key)
    out_legs = []
    for leg in (legs or ()):
        bk = str(leg.get("bookmaker") or "")
        known = bk in _CANONICAL_BOOKS
        can_open = known
        can_prefill = bk in ("FortunaSK", "NikeSK")
        out_legs.append({
            "bookmaker": bk,
            "sport": sport or "*",
            "market_family": mf,
            "open": can_open,
            "prefill": can_prefill,
            "verify": False,
            "hud_verify": False,
            "profile_empty_slip_click": False,
            "supported_level": ("full" if can_prefill else "open_only" if can_open else "unsupported"),
            "verification_level": "fallback",
            "transport": None,
            "last_verified": None,
            "version": None,
            "notes": "support_matrix_unavailable",
        })
    all_open = bool(out_legs) and all(x["open"] for x in out_legs)
    all_prefill = bool(out_legs) and all(x["prefill"] for x in out_legs)
    all_hud = bool(out_legs) and all(x["hud_verify"] for x in out_legs)
    any_prefill = any(x["prefill"] for x in out_legs)
    level = ("full" if all_prefill else "partial" if (all_open and any_prefill)
             else "open_only" if all_open else "unsupported")
    return {
        "matrix_version": None,
        "level": level,
        "all_open": all_open,
        "all_prefill": all_prefill,
        "all_hud_verify": all_hud,
        "legs": out_legs,
    }


def _empty_prep_stats() -> dict:
    return {
        "sample_count": 0,
        "min_samples_required": MIN_PREP_SAMPLES,
        "insufficient_samples": True,
        "median_prep_sec": None,
        "p75_prep_sec": None,
        "min_prep_sec": None,
        "max_prep_sec": None,
        "label_sk": "Nedostatok meraní",
        "filters": {"bookmaker": None, "sport": None, "market_family": None, "books": None},
    }


def evaluate_feasibility(view_row: dict, *, raw_row: dict, reval: dict | None, alloc: dict | None,
                         prelim: dict | None, running: bool, now: float | None,
                         verified: bool, proved: bool, actionable: bool,
                         actionable_until: float | None, manual_review_until: float | None,
                         policy=None, support_module=None) -> dict:
    """3-Tier Feasibility Model (Idea #1): strictly separates (a) math, (b) verification, (c) technical.

    Hard invariants:
    - Zero private BetTracker balances read or exposed.
    - Zero TTL loosening: respects exact PREMATCH 300s / 30s / 15s (ROI>=10% / ROI>=20%) policy.
    """
    legs = raw_row.get("legs") or ()
    is_live = bool(raw_row.get("live"))
    default_pol = freshness.DEFAULT_PREMATCH_POLICY
    pol = policy if policy is not None else default_pol

    # --- Tier 1: Mathematical validity (no private balances) ---
    prices = [_num(l.get("price")) for l in legs]
    odds_valid = len(legs) >= 2 and all(p is not None and p > 1.0 for p in prices)
    implied_sum = round(sum(1.0 / p for p in prices), 6) if odds_valid else None
    theo_roi = (round((1.0 / implied_sum - 1.0) * 100.0, 4)
                if (implied_sum is not None and implied_sum > 0) else None)
    active_alloc = (alloc if isinstance(alloc, dict)
                    else (prelim if isinstance(prelim, dict) else None))
    coverage_verified = bool(
        isinstance(active_alloc, dict)
        and active_alloc.get("valid")
        and active_alloc.get("payout_basis") != "legs_only"
        and active_alloc.get("states")
    )
    roi_pct = None
    for cand in (
        active_alloc.get("profit_pct") if isinstance(active_alloc, dict) else None,
        view_row.get("confirmed_profit"),
        raw_row.get("profit"),
        theo_roi,
    ):
        v = _num(cand)
        if v is not None:
            roi_pct = v
            break
    math_blockers: list[str] = []
    if len(legs) < 2:
        math_blockers.append("insufficient_legs")
    elif not odds_valid:
        math_blockers.append("odds_invalid")
    elif implied_sum is not None and implied_sum >= 1.0:
        math_blockers.append("implied_sum_not_profitable")
    if roi_pct is None or roi_pct <= 0:
        math_blockers.append("roi_non_positive")
    if isinstance(active_alloc, dict):
        if not active_alloc.get("valid"):
            math_blockers.append("allocation_invalid")
        if active_alloc.get("payout_basis") == "legs_only":
            math_blockers.append("coverage_unverified")
        worst_p = _num(active_alloc.get("worst_profit"))
        if active_alloc.get("profitable") is False or (worst_p is not None and worst_p <= 0):
            math_blockers.append("roi_non_positive")
    math_blockers = list(dict.fromkeys(math_blockers))
    math_valid = len(math_blockers) == 0
    math_tier = {
        "valid": math_valid,
        "status": "valid" if math_valid else "invalid",
        "odds_valid": odds_valid,
        "implied_sum": implied_sum,
        "roi_pct": round(roi_pct, 3) if roi_pct is not None else None,
        "theoretical_roi_pct": theo_roi,
        "coverage_verified": coverage_verified,
        "blockers": math_blockers,
    }

    # --- Tier 2: Verification (identity + settlement + quote freshness 300/30/15s) ---
    eff_profit = _num(view_row.get("confirmed_profit"))
    if eff_profit is None:
        eff_profit = roi_pct
    if is_live:
        live_ma = _num(raw_row.get("max_age"))
        candidate_ttl_sec = float(live_ma) if live_ma is not None else 30.0
        fresh_enough_sec = float(live_ma) if live_ma is not None else 15.0
        policy_max_age_sec = float(live_ma) if live_ma is not None else None
        high_roi_strict = False
        high_roi_reconfirm = False
    else:
        candidate_ttl_sec = float(getattr(pol, "candidate_ttl_sec", default_pol.candidate_ttl_sec))
        fresh_enough_sec = float(getattr(pol, "publish_fresh_without_reval_sec",
                                         default_pol.publish_fresh_without_reval_sec))
        high_thr = float(getattr(pol, "high_profit_threshold_pct", default_pol.high_profit_threshold_pct))
        review_thr = float(getattr(pol, "high_roi_review_threshold_pct", default_pol.high_roi_review_threshold_pct))
        try:
            policy_max_age_sec = float(pol.publish_age_limit(eff_profit))
        except Exception:
            policy_max_age_sec = float(default_pol.publish_age_limit(eff_profit))
        high_roi_strict = bool(eff_profit is not None and eff_profit >= high_thr)
        high_roi_reconfirm = bool(
            raw_row.get("high_roi_review")
            or (eff_profit is not None and eff_profit >= review_thr)
        )

    ident_until = _num(raw_row.get("identity_valid_until"))
    ident_expired = bool(ident_until is not None and now is not None and ident_until <= now)
    id_verified = bool(verified and not raw_row.get("identity_provisional") and not ident_expired)
    if id_verified:
        identity_status = "verified"
    elif raw_row.get("identity_provisional"):
        identity_status = "provisional"
    elif ident_expired:
        identity_status = "expired"
    else:
        identity_status = "unverified"

    sett_raw = raw_row.get("settlement")
    sett_status = str(
        raw_row.get("settlement_status")
        or ("compatible" if sett_raw == "verified" else "incompatible" if sett_raw == "incompatible" else "unknown")
    )
    sett_compatible = bool(sett_status == "compatible" and sett_raw == "verified")
    sett_warning = raw_row.get("settlement_warning")

    rv_status = (reval.get("status") if isinstance(reval, dict) else None) or "detected"
    view_rv = view_row.get("revalidation") if isinstance(view_row.get("revalidation"), dict) else {}
    est_live = bool(rv_status == "estimated" and view_rv.get("quotes_fresh"))
    quotes_confirmed = bool(proved)
    quotes_fresh = bool(proved or est_live)

    confirmed_at = None
    if (proved or est_live) and isinstance(reval, dict) and not is_live:
        leg_cats = [_num(l.get("confirmed_at")) for l in (reval.get("legs") or ()) if isinstance(l, dict)]
        leg_cats = [c for c in leg_cats if c is not None and c > 0]
        confirmed_at = min(leg_cats) if leg_cats else _num(reval.get("completed_at"))
    elif is_live and proved:
        ups = [_num(l.get("updated")) for l in legs]
        ups = [u for u in ups if u is not None and u > 0]
        confirmed_at = min(ups) if ups else _num(raw_row.get("confirmed_at"))
    else:
        confirmed_at = _num(raw_row.get("confirmed_at"))

    valid_until = (actionable_until if (actionable and actionable_until is not None)
                   else (manual_review_until if (est_live and manual_review_until is not None) else None))
    remaining_sec = (round(max(0.0, valid_until - now), 3)
                     if (valid_until is not None and now is not None) else None)

    if raw_row.get("state") != "active":
        freshness_status = "expired"
    elif rv_status == "invalidated":
        freshness_status = "invalidated"
    elif quotes_confirmed and actionable_until is not None and (now is None or actionable_until > now):
        freshness_status = "confirmed"
    elif rv_status == "confirmed":
        freshness_status = "stale"
    elif est_live:
        freshness_status = "estimated"
    elif rv_status == "refreshing":
        freshness_status = "refreshing"
    else:
        freshness_status = "detected"

    exact_ids = bool(legs) and all(
        l.get("bookmaker") and l.get("fixture") and l.get("market_id") and l.get("selection_id")
        for l in legs
    )
    ver_blockers: list[str] = []
    if not running:
        ver_blockers.append("search_stopped")
    if raw_row.get("state") != "active":
        ver_blockers.append("opportunity_inactive")
    if raw_row.get("identity_provisional"):
        ver_blockers.append("identity_provisional")
    elif ident_expired:
        ver_blockers.append("identity_expired")
    elif not id_verified:
        ver_blockers.append("identity_unverified")
    if sett_status == "incompatible" or sett_raw == "incompatible":
        ver_blockers.append("settlement_incompatible")
    elif not sett_compatible:
        ver_blockers.append("settlement_unknown")
    if raw_row.get("klass") != "confirmed":
        ver_blockers.append("klass_not_confirmed")
    if rv_status == "invalidated":
        ver_blockers.append("revalidation_invalidated")
    elif not quotes_confirmed:
        ver_blockers.append("quotes_stale" if rv_status == "confirmed" else "quotes_unconfirmed")
    if not exact_ids:
        ver_blockers.append("missing_exact_ids")
    if not is_live and quotes_confirmed and not (isinstance(alloc, dict) and alloc.get("valid")
                                                 and alloc.get("guarantee_safe") is True):
        ver_blockers.append("guarantee_unverified")
    if actionable_until is not None and now is not None and actionable_until <= now:
        ver_blockers.append("confirmation_expired")
    if raw_row.get("pending_recheck") and not quotes_confirmed:
        ver_blockers.append("pending_recheck")
    ver_valid = bool(
        actionable
        and len(ver_blockers) == 0
        and actionable_until is not None
        and (now is None or actionable_until > now)
    )
    if ver_valid:
        ver_status = "verified"
    elif sett_status == "incompatible" or sett_raw == "incompatible":
        ver_status = "incompatible"
    elif raw_row.get("state") != "active" or rv_status == "invalidated" or ident_expired or freshness_status == "stale":
        ver_status = "expired"
    elif running and raw_row.get("state") == "active" and (id_verified or quotes_fresh):
        ver_status = "partial"
    else:
        ver_status = "unverified"
    verification_tier = {
        "valid": ver_valid,
        "status": ver_status,
        "identity_verified": id_verified,
        "identity_status": identity_status,
        "identity_valid_until": ident_until,
        "settlement_compatible": sett_compatible,
        "settlement_status": sett_status,
        "settlement_warning": sett_warning,
        "freshness_status": freshness_status,
        "quotes_confirmed": quotes_confirmed,
        "quotes_fresh": quotes_fresh,
        "policy_max_age_sec": policy_max_age_sec,
        "candidate_ttl_sec": candidate_ttl_sec,
        "fresh_enough_sec": fresh_enough_sec,
        "high_roi_strict_freshness": high_roi_strict,
        "requires_high_roi_reconfirm": high_roi_reconfirm,
        "confirmed_at": confirmed_at,
        "valid_until": valid_until,
        "remaining_sec": remaining_sec,
        "blockers": ver_blockers,
    }

    # --- Tier 3: Technical / operational realizability ---
    bks = [str(l.get("bookmaker") or "") for l in legs]
    distinct_bookmakers = len(legs) >= 2 and all(bks) and len(set(bks)) == len(bks)
    fams = [str(l.get("family") or l.get("bookmaker") or "") for l in legs]
    distinct_families = len(legs) >= 2 and all(fams) and len(set(fams)) == len(fams)
    sport = (raw_row.get("event") or {}).get("sport")
    market_key = str(raw_row.get("market") or "")
    sup = _opportunity_support(legs, sport, market_key, support_module=support_module)
    legs_support = sup["legs"]
    all_open = bool(sup["all_open"])
    all_prefill = bool(sup["all_prefill"])
    all_hud = bool(sup["all_hud_verify"])
    any_prefill = any(bool(ls.get("prefill")) for ls in legs_support)
    if all_open and all_prefill:
        sup_level = "full"
    elif all_open and any_prefill:
        sup_level = "partial"
    elif all_open:
        sup_level = "open_only"
    else:
        sup_level = "unsupported"
    support_summary = {
        "level": sup_level,
        "matrix_version": sup["matrix_version"],
        "all_open": all_open,
        "all_prefill": all_prefill,
        "all_hud_verify": all_hud,
    }
    storno_order = recommend_storno_order(legs)

    tech_blockers: list[str] = []
    tech_warnings: list[str] = []
    if len(legs) < 2:
        tech_blockers.append("insufficient_legs")
    if not distinct_bookmakers:
        tech_blockers.append("same_bookmaker")
    elif not distinct_families:
        tech_blockers.append("same_family")
    if is_live:
        tech_blockers.append("not_prematch")
    if not exact_ids:
        tech_blockers.append("missing_native_ids")
    if not is_live and now is not None:
        if any((_num(l.get("native_start")) is not None and _num(l.get("native_start")) <= now) for l in legs):
            tech_blockers.append("event_started")
    if any(step["jurisdiction_blocked"] for step in storno_order):
        tech_blockers.append("jurisdiction_blocked")
    if not all_open:
        tech_blockers.append("leg_not_openable")

    if any((step["storno_online"] != "verified" and not step["jurisdiction_blocked"]) for step in storno_order):
        tech_warnings.append("no_online_storno")
    if sup_level == "partial":
        tech_warnings.append("partial_prefill_support")
    elif sup_level == "open_only":
        tech_warnings.append("open_only_support")
    if all_open and any(((l.get("deep_link") or {}).get("event_url") is None) for l in legs):
        tech_warnings.append("missing_event_url")

    tech_valid = len(tech_blockers) == 0
    technical_tier = {
        "valid": tech_valid,
        "status": "realizable" if tech_valid else "blocked",
        "distinct_bookmakers": distinct_bookmakers,
        "distinct_families": distinct_families,
        "is_prematch": not is_live,
        "all_legs_openable": all_open,
        "all_legs_prefillable": all_prefill,
        "all_legs_hud_verifiable": all_hud,
        "support_level": sup_level,
        "support_summary": support_summary,
        "support_matrix_version": sup["matrix_version"],
        "legs_support": legs_support,
        "storno_order": storno_order,
        "blockers": tech_blockers,
        "warnings": tech_warnings,
    }

    realizable = bool(math_valid and ver_valid and tech_valid)
    if realizable:
        tier_summary = "realizable"
        blocking_tier = None
    elif not math_valid:
        tier_summary = "math_invalid"
        blocking_tier = "math"
    elif not ver_valid:
        tier_summary = "verification_blocked"
        blocking_tier = "verification"
    else:
        tier_summary = "technical_blocked"
        blocking_tier = "technical"

    return {
        "math": math_tier,
        "verification": verification_tier,
        "technical": technical_tier,
        "realizable": realizable,
        "tier_summary": tier_summary,
        "blocking_tier": blocking_tier,
        "blockers": list(dict.fromkeys(math_blockers + ver_blockers + tech_blockers)),
    }


def _build_actionable_window(*, raw_row: dict, verification: dict, persisted_ep: dict | None,
                             prep_stats: dict | None) -> dict:
    """Real actionable time-window metrics: lifecycle timestamps + real prep median (never loosens TTL)."""
    pep = persisted_ep or {}
    det_at = (_num(pep.get("detected_at")) or _num(raw_row.get("detected_at"))
              or _num(raw_row.get("active_since")) or _num(raw_row.get("first_seen")))
    ver_at = _num(pep.get("verified_at")) or _num(raw_row.get("verified_at"))
    if ver_at is None and verification.get("identity_verified") and verification.get("settlement_compatible"):
        ver_at = det_at
    conf_at = _num(verification.get("confirmed_at")) or _num(pep.get("confirmed_at")) or _num(raw_row.get("confirmed_at"))
    prep_start = _num(pep.get("prep_started_at"))
    prep_finish = _num(pep.get("prep_finished_at"))
    inactive = raw_row.get("state") != "active"
    ended_at = _num(raw_row.get("invalid_at")) if inactive else _num(pep.get("ended_at"))
    end_cause = raw_row.get("end_cause") if inactive else pep.get("end_cause")

    valid_until = verification.get("valid_until")
    rem_sec = verification.get("remaining_sec")
    ps = prep_stats if isinstance(prep_stats, dict) else _empty_prep_stats()
    insufficient = bool(ps.get("insufficient_samples", True))
    median_prep = None if insufficient else _num(ps.get("median_prep_sec"))
    sample_count = int(ps.get("sample_count") or 0)
    min_req = int(ps.get("min_samples_required") or MIN_PREP_SAMPLES)
    if insufficient or median_prep is None or rem_sec is None:
        margin_sec = None
        likely_enough = None
    else:
        margin_sec = round(float(rem_sec) - float(median_prep), 3)
        likely_enough = bool(float(rem_sec) >= float(median_prep))

    return {
        "detected_at": det_at,
        "verified_at": ver_at,
        "confirmed_at": conf_at,
        "prep_started_at": prep_start,
        "prep_finished_at": prep_finish,
        "ended_at": ended_at,
        "end_cause": end_cause,
        "valid_until": valid_until,
        "remaining_confirmation_sec": rem_sec,
        "policy_max_age_sec": verification.get("policy_max_age_sec"),
        "candidate_ttl_sec": verification.get("candidate_ttl_sec"),
        "fresh_enough_sec": verification.get("fresh_enough_sec"),
        "median_prep_sec": median_prep,
        "sample_count": sample_count,
        "min_samples_required": min_req,
        "insufficient_samples": insufficient,
        "window_vs_prep_margin_sec": margin_sec,
        "likely_enough_time": likely_enough,
        "ttl_extended": False,
    }


def _merge_active_return_info(gk: str, *, raw_row: dict, db_ret: dict | None,
                              persisted_ep: dict | None, now: float | None,
                              proved: bool, verification: dict) -> dict:
    """Merge persisted group_key return history with the current in-memory episode without double counting."""
    row_since = _num(raw_row.get("active_since")) or _num(raw_row.get("first_seen"))
    row_last = _num(raw_row.get("last_seen")) or row_since
    row_best = _num(raw_row.get("best_profit"))
    row_profit = _num(raw_row.get("profit"))
    row_peak = max((v for v in (row_best, row_profit) if v is not None), default=None)

    live_cur_ver_sec = 0.0
    conf_at = _num(verification.get("confirmed_at"))
    val_until = _num(verification.get("valid_until"))
    if proved and conf_at is not None and now is not None:
        cap_end = min(now, val_until) if val_until is not None else now
        if cap_end > conf_at:
            live_cur_ver_sec = round(cap_end - conf_at, 3)

    if db_ret is None:
        occ = 1
        ret_cnt = 0
        fseen = row_since
        lseen = row_last
        peak = round(row_peak, 3) if row_peak is not None else None
        ver_occ = 1 if proved else 0
        total_ver_sec = live_cur_ver_sec
        dom_cause = None
        dom_count = 0
        dom_kind = None
        end_causes: dict[str, int] = {}
    else:
        already_persisted = persisted_ep is not None
        occ = int(db_ret.get("occurrence_count") or 0) + (0 if already_persisted else 1)
        ret_cnt = max(0, occ - 1)
        f_cands = [v for v in (_num(db_ret.get("first_seen_at")), row_since) if v is not None]
        l_cands = [v for v in (_num(db_ret.get("last_seen_at")), row_last) if v is not None]
        p_cands = [v for v in (_num(db_ret.get("peak_roi_pct")), row_peak) if v is not None]
        fseen = min(f_cands) if f_cands else None
        lseen = max(l_cands) if l_cands else None
        peak = round(max(p_cands), 3) if p_cands else None
        ver_occ = int(db_ret.get("verified_occurrence_count") or 0)
        db_total_ver = float(db_ret.get("total_valid_verification_sec") or 0.0)
        if already_persisted:
            ep_was_ver = bool(persisted_ep.get("was_verified"))
            ep_ver_sec = float(persisted_ep.get("valid_verification_sec") or 0.0)
            if proved and not ep_was_ver:
                ver_occ += 1
            if live_cur_ver_sec > ep_ver_sec:
                db_total_ver += (live_cur_ver_sec - ep_ver_sec)
        else:
            if proved:
                ver_occ += 1
                db_total_ver += live_cur_ver_sec
        total_ver_sec = round(max(0.0, db_total_ver), 3)
        dom_cause = db_ret.get("dominant_end_cause")
        dom_count = int(db_ret.get("dominant_end_cause_count") or 0)
        dom_kind = db_ret.get("dominant_end_kind")
        end_causes = dict(db_ret.get("end_causes") or {})

    ago = round(max(0.0, float(now) - float(fseen)), 3) if (now is not None and fseen is not None) else None
    return {
        "group_key": gk,
        "is_returning": ret_cnt > 0,
        "occurrence_count": occ,
        "return_count": ret_cnt,
        "first_seen_at": fseen,
        "last_seen_at": lseen,
        "first_seen_ago_sec": ago,
        "peak_roi_pct": peak,
        "verified_occurrence_count": ver_occ,
        "total_valid_verification_sec": total_ver_sec,
        "dominant_end_cause": dom_cause,
        "dominant_end_cause_count": dom_count,
        "dominant_end_kind": dom_kind,
        "end_causes": end_causes,
    }


@dataclass
class Phase:
    live: bool
    exports: list
    options: dict
    max_age: float | None


@dataclass
class Input:
    """Nemenný vstup jedného cyklu: obe dráhy počítajú z rovnakých exportov, registra aj času `now`."""
    seq: int
    now: float
    evidence: object
    eligibility: dict
    family: dict
    phases: dict
    events: dict
    witnesses: dict
    observed: dict
    revision: dict
    _cache: dict = field(default_factory=dict)
    witness_streams: tuple = ()

    def natives(self, live: bool):
        key = ("natives", live)
        if key not in self._cache:
            self._cache[key] = confidence.witness_events(self.witnesses.get(live, ()), prune_live=bool(live))
        return self._cache[key]

    def observed_index(self, live: bool) -> dict:
        key = ("observed", live)
        if key not in self._cache:
            self._cache[key] = confidence.stamp_index(self.observed[live])
        return self._cache[key]

    def labels(self):
        if "labels" not in self._cache:
            self._cache["labels"] = labels(self.phases)
        return self._cache["labels"]


@dataclass
class Check:
    """Kontrola po výpočte, spoločná pre obe dráhy: rovnaký čas, register a snímka hubu."""
    at: float
    evidence: object
    snapshot: object
    same_registry: bool
    family: dict
    _stamps: dict = field(default_factory=dict)
    base_inp: Input | None = field(default=None, repr=False)
    _witness_rows: dict | None = field(default=None, init=False, repr=False)
    _stream_match: bool | None = field(default=None, init=False, repr=False)

    def stamps(self, live: bool) -> dict:
        if live not in self._stamps:
            if (self.base_inp is not None and live in self.base_inp.observed
                    and self.base_inp.witness_streams):
                if self._stream_match is None:
                    cur_sig = confidence.witness_stream_signature(self.snapshot, self.family)
                    self._stream_match = confidence.witness_streams_match(cur_sig, self.base_inp.witness_streams)
                if self._stream_match:
                    self._stamps[live] = self.base_inp.observed_index(live)
                    return self._stamps[live]
            if self._witness_rows is None:
                self._witness_rows = confidence.witness_snapshot(self.snapshot, self.family)
            self._stamps[live] = confidence.stamp_index(
                confidence.stamp(self._witness_rows[live], prune_live=bool(live)))
        return self._stamps[live]


@dataclass
class Computation:
    found: list
    counts: dict
    observed: set = field(default_factory=set)
    resolved: dict = field(default_factory=dict)
    plans: dict = field(default_factory=dict)
    sigs: dict = field(default_factory=dict)


class Lane:
    """Výpočet jedného profilu: vlastné pamäte párovania/kandidátov a vlastné životné cykly príležitostí."""

    def __init__(self, search: "ArbSearch", key: str, profile: dict):
        self.search, self.key, self.profile = search, key, profile
        self.params = profile["params"]
        self.rules = confidence.Rules.from_params(self.params)
        self.opps: dict[str, dict] = {}
        self._active: dict = {}
        self._candidates = confidence.CandidateMemo()
        self._match = {False: MatchMemo(), True: MatchMemo()}
        self._prematch = ArbMemo()
        self._diagnostic_stamps: dict = {}
        self._diagnostic_revision = None
        self._diagnostic_family = None
        self.last_run = None
        self.runs = 0
        self.error: str | None = None
        self.last_counts: dict = {}
        self.last_input: dict | None = None
        self._blocked_rows: dict[str, dict] = {}   # history-only preliminary záznamy (nikdy active/actionable)

    # ------------------------------------------------------------------ výpočet (len nad vstupom)

    def compute(self, inp: Input) -> Computation:
        counts = {"prematch": 0, "live": 0, "events": dict(inp.events), "identity_decisions": {}, "diagnostic": {}}
        comp = Computation([], counts)
        if not self.params["diagnostic"]:
            counts["diagnostic_disabled"] = True
        for live, ph in inp.phases.items():
            phase = "live" if live else "prematch"
            resolved = resolve_verified(ph.exports, evidence=inp.evidence, memo=self._match[live],
                                        spelling=self.params["spelling_tolerance"],
                                        anchor_bridge=self.params.get("anchor_bridge", False))
            comp.resolved[live] = resolved
            counts["identity_decisions"][phase] = resolved.decisions[:200]
            options = ph.options if live else dict(ph.options, engine=self._prematch)
            ops = classify_opportunities(resolved.confirmed, **options)
            comp.found += [(sb, live, ph.max_age, None) for sb in ops.confirmed + ops.provisional]
            # Alternatíva len pre duplicitnú top kombináciu (tá istá stávkovka vo viacerých
            # nohách): najlepšia distinct kladná kombinácia na tom istom overenom evente z
            # resolve_verified. Ide cez classify_opportunities s rovnakými options (min_profit
            # z Phase) ako bežné found a potom bežnou diagnostic=None vetvou v apply()
            # (publication.validate + aktuálna kohortová kontrola). Žiadny dôkaz sa nekopíruje,
            # pôvodný tip ostáva nedotknutý, kľúč alternatívy sa líši nohami.
            for sb in list(ops.confirmed) + list(ops.provisional):
                books = [l.bookmaker for l in sb.legs]
                if len(set(books)) == len(books):
                    continue
                alt = alternative(sb, total_stake=options["total_stake"],
                                  family=inp.family.__getitem__,
                                  min_profit=options.get("min_profit", 0.0),
                                  max_profit=options.get("max_profit", float("inf")),
                                  max_age_sec=options.get("max_age_sec"),
                                  round_to=options.get("round_to", 0),
                                  books=options.get("books"), now=inp.now)
                if alt is None:
                    continue
                alt_ops = classify_opportunities([alt.event], confirmed_raw=[alt],
                                                 total_stake=options["total_stake"],
                                                 min_profit=options.get("min_profit", 0.0),
                                                 max_profit=options.get("max_profit", float("inf")),
                                                 max_age_sec=options.get("max_age_sec"),
                                                 round_to=options.get("round_to", 0),
                                                 books=options.get("books"),
                                                 now=inp.now, family=inp.family.__getitem__)
                for chosen in alt_ops.confirmed + alt_ops.provisional:
                    if chosen.key == sb.key:
                        continue
                    comp.found.append((chosen, live, ph.max_age, None))
                    counts["alternatives"] = counts.get("alternatives", 0) + 1
            if not self.params["diagnostic"]:
                continue
            comp.observed.add(live)
            plan = self._candidates.get(live, ph.exports, inp.evidence, resolved, inp.family, inp.now,
                                        inp.witnesses.get(live, ()), inp.observed[live], rules=self.rules,
                                        natives=lambda live=live: inp.natives(live))
            comp.plans[live] = plan
            diag = counts["diagnostic"][phase] = dict(plan.counts, opportunities=0, candidates=0,
                                                      stamp_changed=0, native_invalid=0, below_threshold=0)
            if plan.groups:
                before = len(comp.found)
                for sb, rating, native in ArbSearch._diagnostic_opps(
                        ph.exports, resolved, plan, options, inp.evidence.revision):
                    if rating["score"] < self.params["min_confidence"]:
                        diag["below_threshold"] += 1
                        comp.sigs[sb_sig(sb)] = {"stage": "below_threshold", "verified": False,
                                                 "score": rating["score"], "members": list(sb.event.members)}
                        continue
                    comp.found.append((sb, live, ph.max_age, (rating, native)))
                diag["candidates"] = len(comp.found) - before   # matematicky ziskové nad min. maržou a prahom
        self._prematch.sweep()
        return comp

    # ------------------------------------------------------------------ kontrola a životný cyklus (pod zámkom)

    def apply(self, comp: Computation, inp: Input, check: Check) -> list[dict]:
        """Kontrola výsledku v spoločnom okamihu `check`; vráti zmenené záznamy (nové, iný zisk, ukončené)."""
        search, now, family, el, counts = self.search, inp.now, inp.family, inp.eligibility, comp.counts
        current, changes = set(), []
        self._active = {}
        phases = {live for _, live, _, diagnostic in comp.found if diagnostic is not None}
        full_stamps = {live: check.stamps(live) for live in phases} if check.same_registry else {}
        computed = {live: inp.observed_index(live) for live in comp.observed if live in full_stamps}
        checked = {}
        diag_members: dict[bool, set[str]] = {}
        for sb, live, max_age, diagnostic in comp.found:
            sig = sb_sig(sb)
            members = list(sb.event.members)
            if diagnostic is None:
                why = self._call_block_reason(sb, check.evidence, check.at, max_age, family)
                if why is not None:
                    comp.sigs.setdefault(sig, {"stage": f"blocked:{why}", "verified": True, "score": 100,
                                               "members": members})
                    self._capture_blocked(sb, live, max_age, now, family, why, diagnostic=False, changes=changes)
                    continue
                rating = search._verified_confidence(sb)
            else:
                rating, native = diagnostic
                diag = counts["diagnostic"]["live" if live else "prematch"]
                if live not in full_stamps or not confidence.same_members(
                        computed[live], full_stamps[live], sb.event.members):
                    diag["stamp_changed"] += 1          # hlavičky členov sa zmenili počas výpočtu
                    comp.sigs.setdefault(sig, {"stage": "stamp_changed", "verified": False,
                                               "score": rating["score"], "members": members})
                    self._capture_blocked(sb, live, max_age, now, family, "stamp_changed", diagnostic=True,
                                          rating=rating, changes=changes)
                    continue
                if not confidence.native_valid(sb, native, check.at, max_age, search.hub.current_fixture, checked):
                    diag["native_invalid"] += 1         # natívna cena/autorita už nesedí
                    comp.sigs.setdefault(sig, {"stage": "native_invalid", "verified": False,
                                               "score": rating["score"], "members": members})
                    self._capture_blocked(sb, live, max_age, now, family, "native_invalid", diagnostic=True,
                                          rating=rating, changes=changes)
                    continue
                diag["opportunities"] += 1
                diag_members.setdefault(live, set()).update(sb.event.members)
            comp.sigs[sig] = {"stage": "accepted", "verified": diagnostic is None, "score": rating["score"],
                              "members": members}
            counts["live" if live else "prematch"] += 1
            rec = search._record(sb, live, max_age, now, family, rating, diagnostic is not None)
            if not live and False in inp.phases:
                rec["budget"] = inp.phases[False].options["total_stake"]
            old = self.opps.get(rec["key"])
            if old is not None and old["state"] == "active":
                rec["first_seen"] = old["first_seen"]
                rec["detected_at"] = old.get("detected_at") or old["first_seen"]
                rec["verified_at"] = old.get("verified_at") or rec.get("verified_at")
                rec["confirmed_at"] = old.get("confirmed_at")
                rec["best_profit"] = max(old.get("best_profit", 0), rec["profit"])
                rec["changes"] = old.get("changes", 0) + (old["profit"] != rec["profit"])
                rec["active_since"] = old["active_since"]
            # Adopcia až PO priradení epizódy: predchádzajúci genuine výsledok
            # smie prejsť len pri zhodnom fingerprint + episode tagu tejto epizódy.
            if search.revalidator is not None:
                _raw = search.revalidator.state_for(rec["key"])
                _fp = str(_raw.get("fingerprint") or "")
                _ep_tag = _num(_raw.get("episode_since"))
                if _raw.get("status") in ("confirmed", "estimated") and _fp \
                        and _proof_matches(rec, _raw) \
                        and (_ep_tag is None or _ep_tag == rec["active_since"]):
                    rec["revalidation"] = _raw
                    if _raw.get("status") == "confirmed" and rec.get("confirmed_at") is None:
                        rec["confirmed_at"] = _num(_raw.get("completed_at")) or now
                    # The proof can arrive or expire after this scan captured inp.now.
                    if self._publication_proof(rec, _raw, _raw.get("allocation"), now=_now_from_clock(search)):
                        rec["publication_verified"] = True
            rec.update(sig=sig, lane=self.key, input_seq=inp.seq, checked_at=check.at)
            if (old is None or old["state"] != "active" or old["profit"] != rec["profit"]
                    or old.get("identity_verified") != rec.get("identity_verified")
                    or old.get("publication_verified") != rec.get("publication_verified")
                    or old.get("last_seen") != rec.get("last_seen")):
                changes.append(rec)
            self.opps[rec["key"]] = rec
            current.add(rec["key"])
            self._active[rec["key"]] = (sb, max_age, None if diagnostic is None else native)
            self._blocked_rows.pop(rec["key"], None)
        for key, opp in self.opps.items():
            if key not in current and opp["state"] == "active":
                if not el["ok"]:
                    reason, cause, kind = el["reason"], "eligibility", "ended"
                else:
                    reason, cause = search._terminal_reason(opp, now)
                    kind = _end_kind_for_cause(cause)
                fields = {"state": "invalid", "invalid_at": now, "publication_verified": False,
                          "last_seen": max(float(opp.get("last_seen") or 0.0), float(now)),
                          "reason": reason, "end_cause": cause, "end_kind": kind}
                if _identity_revoked(cause):
                    fields["identity_verified"] = False
                opp.update(fields)
                changes.append(opp)
        self._diagnostic_stamps = {
            live: {m: st[m] for m in mems if m in st}
            for live, st in full_stamps.items() if (mems := diag_members.get(live))
        }
        self._prune(now)
        self._diagnostic_revision = check.evidence.revision
        self._diagnostic_family = family
        self.last_run, self.runs, self.error, self.last_counts = now, self.runs + 1, None, counts
        self.last_input = {"seq": inp.seq, "digest": inp.revision["digest"], "at": inp.now}
        if self.key == "A" and search.overlap_producer is not None:
            try:
                # comp.resolved vzniklo pred kontrolnou snímkou. Aj skupina bez
                # arbitráže môže mať medzičasom iný titul pri rovnakých ID.
                verified_events = []
                verified_esports = set()
                verification_errors = 0
                for resolved in comp.resolved.values():
                    for ev in resolved.confirmed:
                        if ev.identity_proof is None:
                            continue
                        if not ev.live and ev.sport == "esports":
                            try:
                                if not current_cohort(ev, check.evidence, check.at, search.hub.identity_candidates,
                                                      spelling=self.params["spelling_tolerance"]):
                                    continue
                            except Exception:
                                # Dokonči novú generáciu bez tejto skupiny, aby nezostal starý boost.
                                verification_errors += 1
                                continue
                            verified_esports.add(id(ev))
                        verified_events.append(ev)
                if verification_errors:
                    log.warning("Overenie identity esportu pre overlap zlyhalo pri %d skupinách", verification_errors)
                diag_cands = []
                for live_flag, p in comp.plans.items():
                    ph = inp.phases.get(live_flag)
                    nat = {ev.id: ev for events in (ph.exports if ph is not None else ()) for ev in events}
                    for members, pairs in p.groups:
                        evs = [nat[m] for m in members if m in nat]
                        if len(evs) >= 2:
                            sc = min((float(getattr(pr, "score", 0.0) or 0.0) for pr in pairs), default=0.0)
                            diag_cands.append(_DiagOverlapGroup(events=evs, score=sc))
                active_sbs = [sb for sb, live, _, _ in comp.found if live or sb.event.sport != "esports"]
                active_sbs.extend(sb for sb, _, native in self._active.values()
                                  if native is None and sb.identity_verified and id(sb.event) in verified_esports)
                if not check.same_registry:
                    verified_events, diag_cands, active_sbs = _recheck_overlap(
                        inp.evidence, check.evidence, verified_events, diag_cands, active_sbs)
                search.overlap_producer.build_and_publish(
                    verified_events=verified_events,
                    diagnostic_candidates=diag_cands,
                    active_surebets=active_sbs,
                    registry_revision=str(inp.revision.get("digest") or ""),
                    now=now,
                )
            except Exception:
                log.warning("publikovanie overlap snapshotu zlyhalo", exc_info=True)
        if self.key == "A" and search.revalidator is not None:
            search.revalidator.prune(current)
            for _k in [k for k in search._reval_last if k not in current]:
                del search._reval_last[_k]   # #9 bounded
            for _k in [k for k in getattr(search, "_reval_runs", {}) if k not in current]:
                del search._reval_runs[_k]
            # Trigger AŽ po `_finish` prvého commitu (#3): odložené do `_lane_run` po
            # `self._finish(...)`, inak fresh_enough job môže zamraziť first_data po revalidácii.
            # Zmraz economically relevant snapshot pod _lock: riadok/legs sú mutable
            # a zdieľané; commit (_finish) beží bez _lock, takže živá referencia
            # by niesla neskoršiu mutáciu/použitie na novú inkarnáciu toho istého kľúča.
            _cmp = getattr(self.search, "compare", None)
            _run_id = _cmp.run["id"] if (_cmp is not None and getattr(_cmp, "run", None)) else "-"
            self._pending_triggers = [
                (_clone_opp(self.opps[key]), ci, now, self.opps[key], _opp_fingerprint(self.opps[key]), _run_id)
                for key in current
                if (ci := self._active.get(key)) is not None
                and self.opps.get(key) is not None and not self.opps[key].get("live")]
        return changes

    def _capture_blocked(self, sb, live: bool, max_age, now: float, family: dict, why: str, *,
                         diagnostic: bool, rating=None, changes: list[dict]) -> None:
        """History-only preliminary záznam pre genuine detekciu zamietnutú bránou pred active.
        Nikdy active/actionable. Identický nepretržitý blokovaný stav sa sploští v pamäti Lane:
        memo môže posunúť len svoj interný `last_seen`, ale do histórie sa nič neemitne (uzavretá
        epizóda je nemenná — bez heartbeatu s novším časom). Materiálna zmena (dôvod/profit/
        provisional/ceny nôh) vytvorí novú terminálnu epizódu v čase vlastnej detekcie."""
        try:
            rec = self.search._record(sb, live, max_age, now, family,
                                      rating if rating is not None else {"score": 100, "pairs": []}, diagnostic)
        except Exception:
            log.debug("blocked záznam sa nepodarilo zostaviť", exc_info=True)
            return
        key = rec["key"]
        prev = self._blocked_rows.get(key)

        def _sig(r):
            return (r.get("reason"), r.get("profit"), bool(r.get("identity_provisional")),
                    _archive_fingerprint(r))

        rec.update(state="invalid", preliminary=True, invalid_at=now,
                   reason=f"blocked:{why}", end_cause=why, end_kind=_end_kind_for_cause(why),
                   identity_verified=False,
                   sig=sb_sig(sb), lane=self.key)
        if isinstance(rec.get("revalidation"), dict):
            rec["revalidation"] = {**rec["revalidation"], "status": "invalidated",
                                   "reason": f"blocked:{why}"}
        if prev is not None and _sig(prev) == _sig(rec):
            # Rovnaký nepretržitý blokovaný stav: sploštiť. Memo ostáva s pôvodným since/invalid_at
            # (identita už emitovaného terminálneho riadka), posúva sa len jeho neviditeľný last_seen
            # pre pruning; žiadny nový history riadok, žiadna mutácia uzavretej epizódy.
            prev["last_seen"] = now
            return
        rec.update(first_seen=now, active_since=now, last_seen=now)
        self._blocked_rows[key] = rec
        active = self.opps.get(key)
        if active is not None and active["state"] == "active":
            return                      # koniec aktívnej rieši terminal vetva, nie preliminary rad
        changes.append(rec)

    def _prune(self, now: float) -> None:
        for key in [k for k, o in self.opps.items()
                    if o["state"] != "active" and now - o["invalid_at"] > KEEP_INVALID_SEC]:
            del self.opps[key]
        gone = sorted((o for o in self.opps.values() if o["state"] != "active"), key=lambda o: o["invalid_at"])
        for o in gone[:max(0, len(gone) - KEEP_INVALID_MAX)]:
            del self.opps[o["key"]]
        # #9 bounded: blocked memo pruned keď kľúč zmizol zo skenu dlhšie než keep okno.
        for key in [k for k, o in self._blocked_rows.items()
                    if now - (o.get("last_seen") or o.get("invalid_at") or now) > KEEP_INVALID_SEC]:
            del self._blocked_rows[key]

    def close_all(self, now: float, reason: str, *, censored: bool = False, end_cause: str | None = None) -> list[dict]:
        """Ukončí aktívne výskyty (chyba, pauza tieňa, zmena profilu); censored = životnosť sa nezapočíta.
        `end_kind` zo stabilnej príčiny (`end_cause` alebo censored→ended), nikdy zo slovenčiny.
        Identity revocácia len pri explicitnom identity veto (`end_cause`)."""
        changes = []
        cause = end_cause or ("censored_close" if censored else "closed")
        kind = "ended" if censored and end_cause is None else _end_kind_for_cause(cause)
        revoked = _identity_revoked(cause)
        for opp in self.opps.values():
            if opp["state"] == "active":
                fields = {"state": "invalid", "invalid_at": now, "reason": reason, "publication_verified": False,
                          "censored": censored, "end_cause": cause, "end_kind": kind}
                if revoked:
                    fields["identity_verified"] = False
                opp.update(fields)
                changes.append(opp)
        self._active.clear()
        return changes

    def _call_block_reason(self, sb, evidence, now, max_age, family):
        fn = self.search._block_reason
        if getattr(fn, "__func__", fn) is ArbSearch._block_reason:
            return fn(sb, evidence, now, max_age, family,
                      spelling=bool(self.params.get("spelling_tolerance", True)))
        return fn(sb, evidence, now, max_age, family)

    def revalidate(self, now: float, evidence, family: dict, stamps_for) -> list[dict]:
        """Bodová kontrola aktívnych príležitostí pri čítaní stavu (rovnaká snímka pre obe dráhy).
        Dôvod tvrdí len pozorované vo vetve, ktorá ukončila. Pri ``native_valid``
        false sa raz zavolá ``_terminal_reason`` pre konkrétny pozorovaný detail
        (napr. zmena ceny na tom istom zápase — prípad #2645); keď ani ten nič
        konkrétne nedá, ``native_invalid`` bez špekulácie."""
        search, changes, checked = self.search, [], {}
        stamps = stamps_for() if (self._active and family == self._diagnostic_family
                                  and evidence.revision == self._diagnostic_revision) else {}
        for key, (sb, max_age, native) in list(self._active.items()):
            fam = {l["bookmaker"]: l["family"] for l in self.opps[key]["legs"]}
            cause = None
            if native is None:
                code = self._call_block_reason(sb, evidence, now, max_age, fam)
                if code is None:
                    self.opps[key]["identity_valid_until"] = sb.identity_valid_until
                    continue
                # Exaktný kód validátora ostáva príčinou (started -> expired);
                # ľudský popis len keď je dostupný a nič netvrdí navyše.
                _detail = {"started": "zápas sa začal"}.get(code)
                why, cause = (_detail or code), code
            elif (now < self.last_run or sb.event.live not in stamps or not confidence.same_members(
                    self._diagnostic_stamps.get(sb.event.live, {}), stamps[sb.event.live], sb.event.members)):
                why, cause = "zmenili sa dôkazy alebo konkurenti párovania", "stamp_changed"
            elif ((not sb.event.live and any(native[mid].start.timestamp() <= now for mid in sb.event.members))):
                why, cause = "zápas sa začal", "started"
            elif not confidence.native_valid(sb, native, now, max_age, search.hub.current_fixture, checked):
                detail_reason, detail_cause = search._terminal_reason(self.opps[key], now)
                if detail_cause != SCAN_ABSENT_CAUSE:
                    why, cause = detail_reason, detail_cause
                else:
                    why, cause = ("natívnu cenu/autoritu už aktuálny pohľad nepotvrdzuje",
                                  "native_invalid")
            else:
                why = None
            if why is not None:
                wcause = cause or "native_invalid"
                fields = {"state": "invalid", "invalid_at": now, "reason": why, "publication_verified": False,
                          "last_seen": max(float(self.opps[key].get("last_seen") or 0.0), float(now)),
                          "end_cause": wcause, "end_kind": _end_kind_for_cause(wcause)}
                if _identity_revoked(wcause):
                    fields["identity_verified"] = False
                self.opps[key].update(fields)
                del self._active[key]
                changes.append(self.opps[key])
            else:
                self.opps[key]["identity_valid_until"] = sb.identity_valid_until
        return changes

    def _live_deadline(self, row: dict, now: float | None) -> float | None:
        """LIVE deadline: min(identity_valid_until, min_leg(updated)+row.max_age).
        identity_valid_until/max_age sú z publication.validate/Phase (LIVE_MAX_AGE_SEC),
        nie PREMATCH publish politiky. `now` dodáva view raz na riadok; chýbajúci/
        neplatný leg čas, max_age alebo now -> None (equality = expired)."""
        if now is None or row.get("state") != "active" or not row.get("identity_verified"):
            return None
        ident = _num(row.get("identity_valid_until"))
        max_age = _num(row.get("max_age"))
        if ident is None or ident <= 0 or max_age is None or max_age <= 0:
            return None
        legs = row.get("legs") or ()
        if not legs:
            return None
        ups = [_num(l.get("updated")) for l in legs]
        if any(u is None or u <= 0 for u in ups):
            return None
        deadline = min(ident, min(ups) + max_age)
        return deadline if deadline > now else None
    def _current_budget(self, row, reval):
        stake = (getattr(self.search, "params", None) or {}).get("stake")
        if stake is not None and row.get("budget", row.get("stake")) != stake:
            return False
        return not reval.get("fingerprint") or _proof_matches(row, reval)

    def _current_proof(self, row: dict, reval: dict | None, alloc: dict | None,
                       now=_MISSING, live_deadline=_MISSING) -> bool:
        """Genuine current proof: PREMATCH len potvrdená revalidation s presne
        zodpovedajúcimi nohami a čerstvou quotou; vek voči `now` (view raz/riadok),
        inak hodiny, inde last_seen len PREMATCH. LIVE: len `_live_deadline`."""
        if (row.get("settlement") != "verified" or row.get("klass") != "confirmed"
                or row.get("settlement_status") == "incompatible"
                or row.get("state") != "active" or not row.get("identity_verified")
                or row.get("end_cause") == "operator_incorrect_match"):
            return False
        if row.get("live"):
            if live_deadline is _MISSING:
                live_now = _now_from_clock(self.search) if now is _MISSING else now
                live_deadline = self._live_deadline(row, live_now)
            return bool(live_deadline is not None)
        if not (isinstance(alloc, dict) and alloc.get("valid") and alloc.get("guarantee_safe") is True):
            return False
        if not reval or reval.get("status") != "confirmed" or not self._current_budget(row, reval):
            return False
        sets = _exact_leg_sets(row["legs"], reval.get("legs") or (), alloc.get("legs") or ())
        if sets is None:
            return False
        rlegs, alegs = sets
        if now is _MISSING:
            now = _now_from_clock(self.search)
        if now is None:
            now = _num(row.get("last_seen"))
        if now is None or now <= 0:
            return False
        policy = getattr(getattr(self.search, "revalidator", None), "policy", None) or freshness.PrematchFreshnessPolicy()
        profit = _num(reval.get("confirmed_profit"))
        if profit is None:
            profit = _num(alloc.get("profit_pct"))
        age_limit = float(policy.publish_age_limit(profit))
        clock_ahead = float(getattr(policy, "clock_ahead_sec", 5.0))
        ep_raw = _num(row.get("active_since"))
        if ep_raw is None:
            ep_raw = _num(row.get("first_seen"))
        episode_start = ep_raw - clock_ahead if (ep_raw is not None and ep_raw > 0) else None
        completed_at = _num(reval.get("completed_at"))
        if completed_at is not None and completed_at > now + clock_ahead:
            completed_at = None
        if episode_start is not None and completed_at is not None and completed_at < episode_start:
            return False
        # episode identity: tag z jobu musí sedieť s epizódou riadku; completed_at
        # priečok sám nerozlíši starú epizódu s rovnakými cenami dokončenú po
        # začiatku novej. Legacy bez tagu (None) -> fallback na completed_at+fp.
        ep_tag = _num(reval.get("episode_since"))
        if ep_tag is not None and ep_raw is not None and ep_tag != ep_raw:
            return False
        for leg in row["legs"]:
            rl = rlegs.get(_leg_key(leg, "fixture"))
            al = alegs.get(_leg_key(leg, "fixture"))
            if rl is None or al is None:
                return False
            if rl.get("fixture_id") != leg.get("fixture") or rl.get("market_id") != leg.get("market_id"):
                return False
            if rl.get("price") != leg.get("price") or al.get("price") != leg.get("price"):
                return False
            cat = _num(rl.get("confirmed_at"))
            if cat is None or cat <= 0:
                return False
            if cat > now + clock_ahead or now - cat > age_limit:
                return False
            if episode_start is not None and cat < episode_start:
                return False
            upd = rl.get("quote_updated_at")
            if upd is not None:
                upd_f = _num(upd)
                if upd_f is None or upd_f <= 0 or upd_f > now + clock_ahead:
                    return False
                if now - upd_f > age_limit and upd_f < cat:
                    return False
        return True

    def _publication_proof(self, row: dict, reval: dict | None, alloc: dict | None, *, now) -> bool:
        """Publication is stricter than actionable: prove the selected price, not just its market."""
        if not isinstance(row, dict) or row.get("live") or row.get("state") != "active":
            return False
        if (row.get("identity_verified") is not True or row.get("identity_provisional")
                or row.get("klass") != "confirmed" or row.get("settlement") != "verified"
                or row.get("settlement_status") != "compatible"
                or row.get("end_cause") == "operator_incorrect_match"):
            return False
        now_f = _num(now)
        until = _num(row.get("identity_valid_until"))
        if now_f is None or until is None or until <= now_f:
            return False
        if not isinstance(reval, dict) or reval.get("status") != "confirmed" \
                or reval.get("guarantee_verified") is not True or reval.get("quotes_fresh") is not True:
            return False
        completed = _num(reval.get("completed_at"))
        episode = _num(row.get("active_since"))
        if (completed is None or completed > now_f or not episode or _num(reval.get("episode_since")) != episode
                or not reval.get("fingerprint") or not self._current_proof(row, reval, alloc, now=now_f)):
            return False
        forced = reval.get("force_fresh") is True
        if row.get("pending_recheck") and not forced:
            return False
        requested = _num(reval.get("requested_at"))
        rlegs = {_leg_key(l, "fixture_id"): l for l in reval["legs"]}
        for leg in row["legs"]:
            rl = rlegs[_leg_key(leg, "fixture")]
            if (rl.get("status") not in ("refreshed", "fresh_enough")
                    or any(not leg.get(k) or leg[k] != rl.get(k) for k in ("price", "outcome", "source"))):
                return False
            stamp = _num(rl.get("selection_confirmed_at"))
            if (not stamp or stamp > completed or stamp < _num(rl.get("confirmed_at"))
                    or stamp < (_num(rl.get("quote_updated_at")) or math.inf)
                    or leg.get("native_role") != rl.get("native_role")):
                return False
            if forced and rl["status"] != "refreshed":
                return False
            if rl["status"] == "refreshed" and (requested is None or requested <= 0 or stamp < requested):
                return False
        return True

    @staticmethod
    def _pilot_projection(view, by_key, now):
        """Never mutate the ordinary market timestamps or partially stamp a pair."""
        rv = view["revalidation"]
        if (len(by_key) != 2 or not rv.get("quotes_fresh") or not rv.get("episode_since")
                or rv["episode_since"] != view.get("active_since")):
            return
        proofs = []
        for leg in view["legs"]:
            proof = by_key.get(_leg_key(leg, "fixture"))
            if not proof or any(leg.get(k) != proof.get(k) for k in ("native_role", "source", "price", "outcome")):
                return
            at = _num(proof.get("pilot_confirmed_at"))
            if (not at or at != _num(proof.get("selection_confirmed_at"))
                    or not at <= (_num(rv.get("completed_at")) or 0) <= now):
                return
            proofs.append(dict(proof, confirmed_at=at, quote_updated_at=at))
        for leg, proof in zip(view["legs"], proofs):
            at = proof["pilot_confirmed_at"]
            leg.update(selection_stamped=True, confirmed_at=at, quote_updated_at=at, quote_age_sec=now-at)
        view["revalidation"] = dict(rv, pilot=True, legs=proofs)

    def _estimated_live(self, row: dict, reval: dict | None, *, running: bool,
                        row_now: float | None) -> bool:
        """Genuine-current odhad: exact bijekcia row/reval/alloc + čerstvostný
        čas čítania (cat aj completed_at) + episode/identity brány. Inak False."""
        if not reval or reval.get("status") != "estimated" or not running or not self._current_budget(row, reval) \
                or row.get("state") != "active" or row_now is None:
            return False
        if (row.get("live") or row.get("settlement") == "incompatible"
                or row.get("settlement_status") == "incompatible"
                or row.get("end_cause") == "operator_incorrect_match"):
            return False
        if row.get("identity_verified"):
            if (_num(row.get("identity_valid_until")) or 0) <= row_now:
                return False
        elif not (row.get("identity_provisional") is True and row.get("klass") == "provisional"
                  and row.get("identity_verified") is False and row.get("identity_valid_until") is None):
            return False
        _alloc = reval.get("allocation") if isinstance(reval.get("allocation"), dict) else None
        if not _alloc or not _alloc.get("valid") or _alloc.get("guarantee_safe") is True \
                or _alloc.get("payout_basis") == "legs_only" or not _alloc.get("states"):
            return False
        _est_profit = _num(reval.get("estimated_profit"))
        _alloc_profit = _num(_alloc.get("profit_pct"))
        if _est_profit is None or _alloc_profit is None or abs(_est_profit - _alloc_profit) >= 0.01:
            return False
        _policy = getattr(getattr(self.search, "revalidator", None), "policy", None) \
            or freshness.PrematchFreshnessPolicy()
        _clock_ahead = float(getattr(_policy, "clock_ahead_sec", 5.0))
        try:
            _age_limit = float(_policy.publish_age_limit(_est_profit))
        except Exception:
            _age_limit = float(freshness.PrematchFreshnessPolicy().publish_age_limit(_est_profit))
        _ep_raw = _num(row.get("active_since"))
        if _ep_raw is None:
            _ep_raw = _num(row.get("first_seen"))
        _ep_start = _ep_raw - _clock_ahead if (_ep_raw is not None and _ep_raw > 0) else None
        _ep_tag = _num(reval.get("episode_since"))
        if _ep_tag is not None and _ep_raw is not None and _ep_tag != _ep_raw:
            return False
        _completed = _num(reval.get("completed_at"))
        if _completed is None or _completed > row_now + _clock_ahead \
                or row_now - _completed > _age_limit:
            return False
        if _ep_start is not None and _completed < _ep_start:
            return False
        sets = _exact_leg_sets(row["legs"], reval.get("legs") or (), _alloc.get("legs") or ())
        if sets is None:
            return False
        _rd, _ad = sets
        for _leg in row["legs"]:
            _rl = _rd.get(_leg_key(_leg, "fixture"))
            _al = _ad.get(_leg_key(_leg, "fixture"))
            if _rl is None or _al is None \
                    or _rl.get("price") != _leg.get("price") or _al.get("price") != _leg.get("price"):
                return False
            _cat = _num(_rl.get("confirmed_at"))
            if _cat is None or _cat <= 0 or _cat > row_now + _clock_ahead \
                    or row_now - _cat > _age_limit:
                return False
            if _ep_start is not None and _cat < _ep_start:
                return False
            _upd = _rl.get("quote_updated_at")
            if _upd is not None:
                _upd_f = _num(_upd)
                if _upd_f is None or _upd_f <= 0 or _upd_f > row_now + _clock_ahead \
                        or (row_now - _upd_f > _age_limit and _upd_f < _cat):
                    return False
        return True

    def _manual_deadline(self, row, rv, now):
        """Only after _estimated_live. A quote proof, never an identity or payout guarantee."""
        episode = _num(row.get("active_since"))
        profit = _num(rv.get("estimated_profit"))
        alloc = rv["allocation"]
        if (episode is None or episode != rv.get("episode_since") or not rv.get("fingerprint")
                or profit is None or profit <= 0 or alloc.get("meets_min_profit") is not True
                or alloc.get("profitable") is not True or rv.get("quotes_fresh") is not True
                or row.get("settlement") not in ("verified", "unverified", "unknown")
                or (row.get("identity_verified") and row.get("klass") != "confirmed")):
            return None
        policy = getattr(self.search.revalidator, "policy", None) or freshness.PrematchFreshnessPolicy()
        limit = policy.publish_age_limit(profit)
        until = rv["completed_at"] + limit
        if row.get("identity_verified"):
            until = min(until, row["identity_valid_until"])
        by_key = {_leg_key(l, "fixture"): l for l in row["legs"]}
        for leg in rv["legs"]:
            original = by_key[_leg_key(leg, "fixture_id")]
            cat = leg["confirmed_at"]
            updated = _num(leg.get("quote_updated_at"))
            if (updated is None or leg.get("status") not in ("fresh_enough", "refreshed")
                    or leg.get("source") not in ("prematch", "prematch-cdp")
                    or leg.get("source") != original.get("source")
                    or leg.get("outcome") != original.get("outcome")
                    or (row.get("pending_recheck") and (rv.get("force_fresh") is not True
                        or _num(rv.get("requested_at")) is None or cat < rv["requested_at"]))
                    or (policy.requires_high_roi_review(profit) and (
                        _num(rv.get("requested_at")) is None or cat < rv["requested_at"]))):
                return None
            until = min(until, min(cat, updated) + limit)
        return until if until > now else None

    def _sanitize_reval(self, row: dict, reval: dict, *, running: bool,
                          row_now: float | None, proved: bool) -> dict:
        """Zdieľaná sanitizácia pre view aj API odpoveď."""
        status = reval.get("status")
        if status == "estimated":
            live = self._estimated_live(row, reval, running=running, row_now=row_now)
            _alloc = reval.get("allocation") if isinstance(reval.get("allocation"), dict) else None
            return {**reval, "confirmed_profit": None, "guarantee_verified": False,
                    "quotes_fresh": live,
                    "estimated_profit": reval.get("estimated_profit") if live else None,
                    "observed_profit": reval.get("estimated_profit"),
                    "allocation": ({**_alloc, "preliminary": True} if (live and _alloc) else None)}
        if status == "invalidated" or (status == "confirmed" and (not proved or not running)):
            return {**reval, "allocation": None, "confirmed_profit": None,
                    "guarantee_verified": False, "quotes_fresh": False,
                    "estimated_profit": None,
                    "observed_profit": reval.get("confirmed_profit")
                    if reval.get("confirmed_profit") is not None
                    else reval.get("estimated_profit")}
        return reval
    def _actionable_until(self, row: dict, reval: dict | None, alloc: dict | None,
                          now=_MISSING, live_deadline=_MISSING) -> float | None:
        """Koniec akčnej platnosti: min(identity expiry, quote validity).
        PREMATCH quote = min_leg(confirmed_at)+publish limit (aj staršia quote_updated_at).
        LIVE: `_live_deadline` z dodaného deadline/now, bez PREMATCH politiky."""
        if (row.get("state") != "active" or not row.get("identity_verified")
                or row.get("settlement") != "verified" or row.get("klass") != "confirmed"):
            return None
        ident = _num(row.get("identity_valid_until"))
        if ident is not None and ident <= 0:
            ident = None
        quote_until = None
        policy = getattr(getattr(self.search, "revalidator", None), "policy", None) or freshness.PrematchFreshnessPolicy()
        def _limit(profit):
            try:
                return float(policy.publish_age_limit(_num(profit)))
            except Exception:
                return float(freshness.PrematchFreshnessPolicy().publish_age_limit(_num(profit)))
        if row.get("live"):
            if not row.get("identity_verified"):
                return None
            if live_deadline is _MISSING:
                live_now = _now_from_clock(self.search) if now is _MISSING else now
                live_deadline = self._live_deadline(row, live_now)
            return live_deadline
        else:
            if not (isinstance(alloc, dict) and alloc.get("valid") and alloc.get("guarantee_safe") is True):
                return None
            if not reval or reval.get("status") != "confirmed":
                return None
            ep_tag = _num(reval.get("episode_since"))
            ep_raw = _num(row.get("active_since"))
            if ep_raw is None:
                ep_raw = _num(row.get("first_seen"))
            if ep_tag is not None and ep_raw is not None and ep_tag != ep_raw:
                return None
            profit = _num(reval.get("confirmed_profit"))
            if profit is None:
                profit = _num(alloc.get("profit_pct"))
            lim = _limit(profit)
            ends = []
            for rl in (reval.get("legs") or ()):
                cat = _num(rl.get("confirmed_at"))
                if cat is None or cat <= 0:
                    return None
                ends.append(cat + lim)
                upd = _num(rl.get("quote_updated_at"))
                if upd is not None and upd > 0 and upd < cat:
                    ends.append(upd + lim)
            if ends:
                quote_until = min(ends)
        cands = [v for v in (ident, quote_until) if v is not None and math.isfinite(v)]
        return min(cands) if cands else None

    def view(self, running: bool, *, history_ctx: dict | None = None, support_module=None,
             pilot_only: bool = False) -> list[dict]:
        opps = []
        if history_ctx is None:
            hist = getattr(self.search, "history", None)
            if hist is not None and callable(getattr(hist, "active_episode_context", None)):
                try:
                    rows_meta = [
                        (_history_group_key(r), str(r.get("key") or ""),
                         float(_num(r.get("active_since")) or _num(r.get("first_seen")) or 0.0))
                        for r in self.opps.values()
                    ]
                    history_ctx = hist.active_episode_context(
                        rows_meta, producer="inspector", lane=self.key, now=_now_from_clock(self.search),
                    )
                except Exception:
                    history_ctx = {}
            else:
                history_ctx = {}
        return_stats_map = history_ctx.get("return_stats") or {}
        persisted_eps = history_ctx.get("persisted_episodes") or {}
        active_by_key = history_ctx.get("active_by_key") or {}
        prep_stats = history_ctx.get("prep_stats")
        policy = getattr(getattr(self.search, "revalidator", None), "policy", None) or freshness.DEFAULT_PREMATCH_POLICY

        rows = self.opps.values()
        if not pilot_only:
            rows = sorted(rows, key=lambda o: (o["state"] != "active", -o["profit"]))
        for row in rows:
            if pilot_only and (row.get("live") or row["state"] != "active"):
                continue
            reval = self.search.revalidator.state_for(row["key"]) if self.search.revalidator is not None else None
            reval_status = reval.get("status") if reval else None
            reval_invalid = bool(reval_status == "invalidated")
            alloc = reval.get("allocation") if reval else None
            row_now = _now_from_clock(self.search)
            live_deadline = self._live_deadline(row, row_now) if row.get("live") else None
            proved = self._current_proof(row, reval, alloc, now=row_now,
                                         live_deadline=live_deadline)
            guarantee_safe = bool(proved and isinstance(alloc, dict) and alloc.get("valid")
                                  and alloc.get("guarantee_safe") is True)
            exact_ids = bool(row["legs"]) and all(
                leg.get("bookmaker") and leg.get("fixture") and leg.get("market_id") and leg.get("selection_id")
                for leg in row["legs"])
            verified = running and row["state"] == "active" and row["identity_verified"]
            # running=False (RAM pauza/stop): verified=False → actionable=False,
            # stakes skryté nižšie; epizódy v pamäti ostávajú active pre TTL/identity
            # a neskoré inflight callbacky. Žiadne actionable stakes pri pauze.
            # Akčné LEN s genuine current proof (Main): detected/refreshing/bez overenia
            # nikdy nie sú akčné — ani keď UI skryje stakes. Žiadny dedičný proof.
            actionable = bool(verified and exact_ids and proved and not reval_invalid)
            view = dict(row, identity_verified=verified, actionable=actionable,
                        allocation=alloc if guarantee_safe else None)
            if isinstance(row.get("settlement_risk_codes"), list):
                view["settlement_risk_codes"] = list(row["settlement_risk_codes"])
            if isinstance(row.get("settlement_tiers"), dict):
                view["settlement_tiers"] = dict(row["settlement_tiers"])
            view["actionable_until"] = None
            # Finding #4: zamietnuté/neaktuálne confirmed pole nesmie leaknúť cez
            # revalidation.allocation/confirmed_profit do UI (app.js fallback).
            # Raw status/reason/legs ostávajú pre badge; money/profit sa potlačí.
            proof_ok = bool(guarantee_safe or (row.get("live") and proved))
            view["manual_review_until"] = None
            _est_live = False
            _use_reval_legs = False
            _reval_by_key = {}
            if reval is not None:
                view_reval = self._sanitize_reval(row, reval, running=running,
                                                  row_now=row_now, proved=proved)
                view["revalidation"] = view_reval
                _est_live = bool(reval_status == "estimated" and view_reval.get("quotes_fresh"))
                if _est_live:
                    view["manual_review_until"] = self._manual_deadline(row, reval, row_now)
                if proof_ok and reval.get("confirmed_profit") is not None:
                    view["confirmed_profit"] = reval["confirmed_profit"]
                else:
                    view["confirmed_profit"] = None
                # quote ages + skutočný `updated` čas z revalidation_only;
                # len z genuine-current odhadu/confirmed, nikdy zo stale epizódy.
                _use_reval_legs = bool(proved or _est_live)
                by_key = {(ls.get("bookmaker"), ls.get("fixture_id") or ls.get("fixture"),
                           ls.get("market_id"), ls.get("selection_id")): ls
                          for ls in ((reval.get("legs") or ()) if _use_reval_legs else ())}
                _reval_by_key = by_key
                if by_key:
                    view["legs"] = [dict(leg,
                                         quote_age_sec=(by_key.get((leg.get("bookmaker"), leg.get("fixture"),
                                                                      leg.get("market_id"), leg.get("selection_id"))) or {}).get("quote_age_sec"),
                                         quote_updated_at=(by_key.get((leg.get("bookmaker"), leg.get("fixture"),
                                                                      leg.get("market_id"), leg.get("selection_id"))) or {}).get("quote_updated_at"))
                                    for leg in row["legs"]]
            prelim = None
            if not guarantee_safe:
                view["allocation"] = None
                # Preliminary money LEN pre aktívny detekovaný/refreshing riadok;
                # nikdy invalidated/expired/incompatible/stopped (UI ich skryje,
                # ale server nesmie poslať stakes, ktorým by mohol veriť fallback).
                prelim_blocked = (reval_invalid or row.get("state") != "active"
                                  or not running or row.get("settlement") == "incompatible"
                                  or row.get("settlement_status") == "incompatible"
                                  or (not row.get("identity_verified")
                                      and not row.get("identity_provisional"))
                                  or (row.get("live") and live_deadline is None))
                prelim = self._preliminary_allocation(row) if (not pilot_only and exact_ids and not prelim_blocked) else None
                if reval_status == "estimated" and _est_live and exact_ids and not prelim_blocked \
                        and isinstance(view_reval, dict) \
                        and isinstance(view_reval.get("allocation"), dict):
                    # Predbežná repriced alokácia z čerstvých cien má prednosť
                    # pred kandidátnou (rovnaké ceny); nikdy akčná.
                    prelim = {**view_reval["allocation"], "preliminary": True}
                if prelim is not None:
                    view["preliminary_allocation"] = prelim
                else:
                    view.pop("preliminary_allocation", None)
            # LIVE eligible: genuine lane proof (bez manuálneho refreshu) -> allocation
            # spočítaná z AKTUÁLNYCH lane cien; incomplete/legs_only -> žiadne stakes.
            live_alloc = None
            if row.get("live") and proved and actionable:
                live_alloc = self._preliminary_allocation(row)
                if live_alloc is not None and live_alloc.get("guarantee_safe") is True:
                    view["allocation"] = live_alloc
                else:
                    live_alloc = None
                    actionable = False
                    view["actionable"] = False
                    view["allocation"] = None
            if not verified and not row["identity_provisional"]:
                view["match_confidence"] = {"score": None, "pairs": []}
            if not actionable:
                view["stake"] = None
                view["allocation"] = None
                view["legs"] = [
                    dict(
                        leg,
                        stake=None,
                        link=None,
                        deep_link={
                            "schema": deeplink.SCHEMA,
                            "bookmaker": leg["bookmaker"],
                            "native_event_id": leg.get("fixture") or "",
                            "native_market_id": leg.get("market_id"),
                            "native_selection_id": leg.get("selection_id"),
                            "event_url": None,
                            "market_url": None,
                            "betslip_url": None,
                            "prefill_params": {},
                            "best_navigation_url": None,
                            "capabilities": None,
                            "limitations": ["unverified_or_not_actionable"],
                        },
                    )
                    for leg in view["legs"]
                ]
            elif guarantee_safe and isinstance(alloc, dict):
                view["stake"] = alloc.get("total_stake", row.get("stake"))
                by_key = {(l.get("bookmaker"), l.get("fixture"), l.get("market_id"), l.get("selection_id")): l
                          for l in (alloc.get("legs") or ())}
                merged = []
                for leg in view["legs"]:      # #5: cez view legs (nesie quote_age z reval), nie row
                    a = by_key.get((leg.get("bookmaker"), leg.get("fixture"), leg.get("market_id"),
                                    leg.get("selection_id"))) or {}
                    m = dict(leg)
                    # Import patrí len do potvrdeného pohľadu, nikdy do archívneho záznamu.
                    target = (leg.get("deep_link") or {}).get("event_url")
                    if a and not row.get("live") and target and leg["bookmaker"] in ("FortunaSK", "NikeSK"):
                        m["deep_link"] = _prematch_link(leg["bookmaker"], leg["fixture"], leg["market_id"],
                                                        leg["selection_id"], target, actionable=True)
                    if a.get("stake") is not None:
                        m["stake"] = a["stake"]
                    if a.get("payout") is not None:
                        m["payout"] = a["payout"]
                    if a.get("price") is not None:
                        m["price"] = a["price"]
                    merged.append(m)
                view["legs"] = merged
            elif row.get("live") and live_alloc is not None:
                view["stake"] = live_alloc.get("total_stake", row.get("stake"))
                by_key = {(l.get("bookmaker"), l.get("fixture"), l.get("market_id"), l.get("selection_id")): l
                          for l in (live_alloc.get("legs") or ())}
                merged = []
                for leg in view["legs"]:
                    a = by_key.get((leg.get("bookmaker"), leg.get("fixture"), leg.get("market_id"),
                                    leg.get("selection_id"))) or {}
                    m = dict(leg)
                    if a.get("stake") is not None:
                        m["stake"] = a["stake"]
                    if a.get("payout") is not None:
                        m["payout"] = a["payout"]
                    if a.get("price") is not None:
                        m["price"] = a["price"]
                    merged.append(m)
                view["legs"] = merged
            view["actionable_until"] = (self._actionable_until(
                row, reval, alloc if guarantee_safe else live_alloc,
                now=row_now, live_deadline=live_deadline) if actionable else None)
            if actionable and row.get("live") and view["actionable_until"] is None:
                # Jednotný deadline: nesmie zostať actionable+None; skry stakes.
                actionable = False
                view["actionable"] = False
                view["stake"] = None
                view["allocation"] = None
                view["legs"] = [dict(leg, stake=None, link=None) for leg in view["legs"]]
            if not actionable:
                view["actionable_until"] = None

            view["publication_verified"] = bool(
                actionable and self._publication_proof(row, reval, alloc, now=row_now))
            if pilot_only:
                # The dispatcher needs the same proof as the UI, not history, feasibility or UX metrics.
                for field in ("settlement_proof", "event", "legs"):
                    if field in view:
                        view[field] = copy.deepcopy(view[field])
                view["group_key"] = _history_group_key(row)
                if _use_reval_legs:
                    self._pilot_projection(view, _reval_by_key, row_now)
                opps.append(view)
                continue

            # Features 1, 2, 3 enrichment (strictly read-only, zero BetTracker balances, zero TTL loosening)
            gk = _history_group_key(row)
            ep_since_f = _num(row.get("active_since")) or _num(row.get("first_seen")) or 0.0
            persisted_ep = persisted_eps.get((str(row.get("key") or ""), float(ep_since_f)))
            if persisted_ep is None and row.get("state") == "active":
                cand_act = active_by_key.get(str(row.get("key") or ""))
                if cand_act is not None and cand_act.get("group_key") == gk:
                    persisted_ep = cand_act
            feas = evaluate_feasibility(
                view,
                raw_row=row,
                reval=reval,
                alloc=alloc if guarantee_safe else live_alloc,
                prelim=prelim,
                running=running,
                now=row_now,
                verified=verified,
                proved=proved,
                actionable=actionable,
                actionable_until=view["actionable_until"],
                manual_review_until=view["manual_review_until"],
                policy=policy,
                support_module=support_module,
            )
            view["group_key"] = gk
            view["feasibility"] = feas
            view["realizable"] = bool(feas["realizable"])
            view["actionable_window"] = _build_actionable_window(
                raw_row=row,
                verification=feas["verification"],
                persisted_ep=persisted_ep,
                prep_stats=prep_stats,
            )
            view["return_info"] = _merge_active_return_info(
                gk,
                raw_row=row,
                db_ret=return_stats_map.get(gk),
                persisted_ep=persisted_ep,
                now=row_now,
                proved=proved,
                verification=feas["verification"],
            )
            eff_profit_for_fresh = _num(view.get("confirmed_profit"))
            if eff_profit_for_fresh is None:
                eff_profit_for_fresh = _num((feas.get("math") or {}).get("roi_pct"))
            if eff_profit_for_fresh is None:
                eff_profit_for_fresh = _num(row.get("profit"))
            opp_fresh, leg_fresh_list = build_opportunity_freshness(
                raw_row=row,
                view_legs=view["legs"],
                reval=reval,
                now=row_now,
                proved=proved,
                est_live=_est_live,
                actionable=actionable,
                actionable_until=view["actionable_until"],
                manual_review_until=view["manual_review_until"],
                policy=policy,
                profit_pct=eff_profit_for_fresh,
            )
            view["legs"] = [
                dict(
                    leg,
                    confirmed_at=(
                        _num((_reval_by_key.get((leg.get("bookmaker"), leg.get("fixture"),
                                                 leg.get("market_id"), leg.get("selection_id"))) or {}).get("confirmed_at"))
                        if _use_reval_legs else None
                    ),
                    freshness=lf,
                )
                for leg, lf in zip(view["legs"], leg_fresh_list)
            ]
            view["freshness"] = opp_fresh
            view["freshness_phase"] = opp_fresh["phase"]
            view["passive_age_sec"] = opp_fresh["passive_age_sec"]
            view["confirmed_age_sec"] = opp_fresh["confirmed_age_sec"]
            opps.append(view)
        return opps

    def _preliminary_allocation(self, row: dict) -> dict | None:
        """Podmienená/predbežná allokácia z kandidátnych cien — len informatívna, nikdy akčná.
        Zobraz len pri overenom matematickom tvare (`payout_basis != legs_only`): `valid=True`
        s `legs_only` nie je pokrytie (Main) — genuine neúplný/neurčitý trh stakes neukazuje.
        Calculable preliminary pri presnom tvare sa zachová bez ohľadu na identity stav."""
        try:
            from ..arbitrage import allocation_presentation, leg_market
            opp_market = str(row.get("market") or "")
            source = [{"outcome": l.get("outcome"), "bookmaker": l.get("bookmaker"), "price": l.get("price"),
                       "market": (leg_market(opp_market, str(l.get("outcome") or "")) if opp_market else l.get("market"))}
                      for l in row["legs"]]
            if not row.get("live") and not self._current_budget(row, {}):
                return None
            total = row.get("budget", row.get("stake"))
            if not (isinstance(total, (int, float)) and total > 0):
                total = None
            _sr = getattr(self.search.revalidator, "_stake_round", None) if self.search.revalidator is not None else None
            _min_p = (getattr(self.search, "params", None) or {}).get("min_profit")
            if _min_p is None:
                _min_p = config.LIVE_MIN_PROFIT if row.get("live") else config.MIN_PROFIT
            alloc = allocation_presentation(
                source, total, round_to=float(_sr if _sr is not None else config.STAKE_ROUND),
                min_profit_pct=float(_min_p),
                sport=(row.get("event") or {}).get("sport"), settlement=row.get("settlement"), klass=row.get("klass"),
                market=opp_market or None)
            if not isinstance(alloc, dict) or not alloc.get("valid"):
                return None
            if alloc.get("payout_basis") == "legs_only":
                return None          # bez overeného pokrytia žiadne stakes projekcie
            if not alloc.get("states"):
                return None
            for dst, src_leg in zip(alloc.get("legs") or (), row["legs"]):
                dst.update({"fixture": src_leg.get("fixture"), "market_id": src_leg.get("market_id"),
                            "selection_id": src_leg.get("selection_id"),
                            "updated": src_leg.get("updated")})
            alloc["preliminary"] = True
            return alloc
        except Exception:
            return None


@dataclass(slots=True)
class _DiagOverlapGroup:
    events: list
    score: float = 0.0


def _recheck_overlap(previous, evidence, verified, diagnostics, active):
    """C3 po zmene registra počas výpočtu. Pôvodný plán ostáva pre ručnú revíziu."""
    if not evidence.available:
        return [], [], []

    def allowed(members):
        return not _denied_members(sorted(members), evidence.denied)

    # Producent priraďuje zisk podľa natívneho ID. Zamietnutá skupina môže
    # zdieľať člena s platnou skupinou, preto filtrujeme aj samotný zdroj príznaku.
    verified = [ev for ev in verified if allowed(ev.members)]
    diagnostics = [group for group in diagnostics if allowed(ev.id for ev in group.events)]
    active = [sb for sb in active if allowed(sb.event.members)]
    if previous.records == evidence.records:
        # Samotný zákaz páru nevyžaduje nové odvodenie podpisov ani čítanie hubu.
        return verified, diagnostics, active

    revoked, errors = set(), 0
    for ev in verified:
        if not ev.live and ev.sport == "esports":
            continue  # current_cohort už overil aj dôkaz s novým registrom
        try:
            # EvidenceSnapshot zdieľa nezmenené väzby podľa knihy, zdroja a športu.
            if all(previous.bindings(*sig.scope, ev.sport) is evidence.bindings(*sig.scope, ev.sport)
                   for sig in ev.identity_proof.signatures.values()):
                continue
            if verify_event_group(ev, evidence):
                continue
        except Exception:
            # Zverejni novú generáciu aj pri chybe jedného dôkazu.
            errors += 1
        revoked.add(id(ev))
    if errors:
        log.warning("Overenie dôkazu pre overlap zlyhalo pri %d skupinách", errors)
    return ([ev for ev in verified if id(ev) not in revoked], diagnostics,
            [sb for sb in active if id(sb.event) not in revoked])


TIPSPORT_BOOK = "TipsportSK"
# Rovnaký kľúč ako pri audite: nerozdeľ rozhodnutie o jednom natívnom zápase do dvoch návrhov.
REVIEW_EVENT_DEDUP = "ws3_match_audit|event_match|TipsportSK|prematch-cdp|fixture:{}"


def _review_cases(plan, native):
    for mid, rivals in plan.alternatives.items():
        if mid not in native or native[mid].identity_source != (TIPSPORT_BOOK, "prematch-cdp"):
            continue
        peers = sorted(p for p in rivals if p in native)
        if peers:
            digest = hashlib.sha256(json.dumps(peers).encode()).hexdigest()
            key = REVIEW_EVENT_DEDUP.format(mid.partition(":")[2]) + "|alternatives:" + digest
            yield key, mid, (mid, *peers), [rivals[p] for p in peers if rivals[p]], plan.outcomes.get(mid, "ambiguous:orientation")
    for members, pairs in plan.groups:
        tips = [mid for mid in members if mid in native and native[mid].identity_source == (TIPSPORT_BOOK, "prematch-cdp")]
        if len(tips) != 1 or any(mid not in native for mid in members):
            continue
        mid, = tips
        yield REVIEW_EVENT_DEDUP.format(mid.partition(":")[2]), mid, members, pairs, None


def _review_proposals(cases, native, known):
    for key, mid, members, pairs, collision in cases:
        if key in known:
            continue
        event = native[mid]
        fid = mid.partition(":")[2]
        comparisons = [{"peer": p.b if p.a == mid else p.a, "orientation": p.orientation, "score": p.score,
                        "home_score": p.home, "away_score": p.away, "kickoff_delta_seconds": p.kickoff_seconds,
                        "support": p.support, "missing": p.missing} for p in pairs if mid in (p.a, p.b)]
        if collision:
            scored = {p["peer"] for p in comparisons}
            comparisons.extend({"peer": peer, "orientation": "unknown", "score": None}
                               for peer in members if peer != mid and peer not in scored)
        if not fid or not comparisons:
            continue
        members_native = [{"member": k, "source": native[k].identity_source, "fixture_id": k.partition(":")[2],
                           "home": native[k].home, "away": native[k].away, "competition": native[k].league,
                           "start": native[k].start.isoformat() if native[k].start else None,
                           "refs": native[k].refs} for k in members]
        yield dict(category="identity", entity_type="event_match", bookmaker=TIPSPORT_BOOK, source="prematch-cdp",
                   sport=event.sport, competition=event.league or "", dedup_key=key,
                   native_identifiers={"tipsport_fixture_id": fid, "members": members_native, "pairs": comparisons},
                   raw_labels={"home": event.home, "away": event.away},
                   alternative_candidates=[p["peer"] for p in comparisons],
                   existing_evidence={"provenance": "inspector_lane_a_candidates", "verified": False,
                                      **({"collision": collision} if collision else {})},
                   reason=("Kolízia v párovaní. Alternatívy posúdiť samostatne; zhodu nemožno predpokladať."
                           if collision else "Diagnostická zhoda bez overenej identity; skontrolovať zápas a orientáciu strán."),
                   impact_score=min((p["score"] for p in comparisons if p["score"] is not None), default=0))



def _err_str(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"


def _im_retryable(e: BaseException) -> bool:
    import sqlite3
    return isinstance(e, (sqlite3.Error, OSError, TimeoutError))






class ArbSearch:
    def __init__(self, hub, clock=time.time, interval: float = SCAN_SEC, *, profiles=None, history=None, guard=None,
                 overlap_producer=None, revalidator=None, review_queue=None, registry_path: str | None = None,
                 archive_writer=None, incorrect_match_journal=None, telegram_alerter=None):
        self.hub, self._clock, self.interval = hub, clock, interval
        self.overlap_producer = overlap_producer
        self.review_queue = review_queue
        self.registry_path = registry_path or config.MATCH_STORE_FILE
        self._incorrect_match_journal_path = str(self.registry_path) + ".incorrect-match-journal.sqlite3"
        self._incorrect_match_journal = incorrect_match_journal
        self.telegram_alerter = telegram_alerter
        self._imj_drain_lock = threading.Lock()
        self._im_review_inflight: set[str] = set()
        self._im_review_lock = threading.Condition(threading.Lock())
        self.revalidator = revalidator if revalidator is not None else ArbRevalidator(
            hub, clock=clock, review_queue=review_queue, auto_enabled=True,
        )
        self._reval_transition_lock = threading.Lock()
        self._reval_last: dict[str, tuple] = {}
        self._reval_runs: dict[str, str] = {}   # dispatch run per key (neskoré callbacky po compare.end)
        self.revalidator.set_transition_hook(self._on_revalidation_transition)
        self._last_ops_review_sync = 0.0
        self._ops_sync_lock = threading.Lock()
        self._ops_sync_thread: threading.Thread | None = None
        self._ops_sync_running = False
        self._ops_sync_pending_now: float | None = None
        self._ops_sync_stop = threading.Event()
        self._next_identity_review = 0.0
        self._lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._worker_stopping = False   # retiring worker: brána pre start() do finally exitu
        self._worker_id = 0
        self._worker_owner: threading.Thread | None = None
        self._worker_seq = 0
        self.running = False
        try:
            stake = total_stake()
        except (ValueError, OSError):
            stake = None  # iba explicitný štart s platným vkladom opraví nastavenie
        self.params: dict = {"stake": stake}
        self.profiles = profiles if profiles is not None else match_profiles.ProfileStore(None, clock)
        self.history = history
        self.archive_writer = archive_writer
        self.guard = guard if guard is not None else ShadowGuard(clock=clock)
        self.compare = Comparison(clock)
        self.started_at = self.stopped_at = None
        self.error: str | None = None
        self._seq = 0
        self._saved_run = 0.0
        self._state_rev = None
        self.pilot_dispatcher = None
        self._pilot_snapshot_seq = 0
        self.lanes: dict[str, Lane] = {}
        self._sync(self.profiles.snapshot(), self._clock())
        self._hub_wake_guard()
        add_listener = getattr(hub, "add_change_listener", None)
        if callable(add_listener):
            add_listener(self._on_hub_change)

    @staticmethod
    def _pilot_v2_enabled(disp) -> bool | None:
        """Policy reads may do I/O. Only an absent method defaults to legacy."""
        try:
            enabled = getattr(disp, "pilot_v2_enabled", _MISSING)
            value = False if enabled is _MISSING else enabled()
            return value if type(value) is bool else None
        except Exception as exc:
            log.warning("Pilot policy unavailable: %s", type(exc).__name__)
            return None

    @staticmethod
    def _pilot_candidate_status(row, rv):
        # A previous episode's result is never evidence for this one.
        if (rv.get("episode_since") not in (None, row["active_since"])
                or rv.get("fingerprint") and not _proof_matches(row, rv)):
            return "detected"
        return rv.get("status")

    @staticmethod
    def _pilot_candidate(row, active, status, now):
        """Lane A detection only. Never use a publication deadline as quote age for v2."""
        score = _num((row.get("match_confidence") or {}).get("score"))
        event = row.get("event") or {}
        if (not active or row.get("state") != "active" or row.get("end_cause")
                or row.get("live") is not False or event.get("live") is not False
                or row.get("identity_conflict") or event.get("identity_conflict")
                or row.get("operator_blocked") or row.get("identity_blocked")
                or row.get("identity_status") not in (None, "verified", "provisional", "diagnostic")
                or row.get("klass") not in ("confirmed", "provisional")
                or status not in ("detected", "refreshing", "estimated", "confirmed")
                or score is None or not 60 <= score <= 100 or (_num(row.get("profit")) or 0) < 1
                or row.get("settlement") == "incompatible" or row.get("settlement_status") == "incompatible"
                or not 0 < (_num(row.get("active_since")) or 0) <= now < (_num(event.get("start")) or 0)
                or len(row["legs"]) != 2 or len(active[0].legs) != 2):
            return False
        sb, _, native = active
        if (row.get("identity_provisional") is not (native is not None)
                or row.get("identity_verified") is not (native is None)
                or sb.key != row["key"] or sb.market != row["market"] or sb.profit_pct < 1):
            return False
        for leg, scanned in zip(row["legs"], sb.legs):
            fields = native_fields(scanned)
            if (not fields or scanned.quote.continuity is None
                    or any(leg.get(k) != fields[k] for k in ("source", "fixture", "market_id", "selection_id"))
                    or (leg["bookmaker"], leg["price"], leg["outcome"]) != (
                        scanned.bookmaker, scanned.price, scanned.outcome)
                    or not 0 < (_num(leg.get("observed_at")) or 0) <= now < (_num(leg.get("native_start")) or 0)):
                return False
        return True

    def _pilot_candidate_current(self, lane, view, active, until, *, retained=None):
        """Read only the native targets and rivals, even inside an older Hub snapshot."""
        evidence = evidence_snapshot(now=self._clock())
        if not evidence.available:
            return None
        cleared = set()

        def identity(scanned, lanes, now, **kwargs):
            return self._alert_identity(scanned, lane, lanes, evidence, cleared, now, **kwargs)

        if retained is None:
            snap = self._alert_snapshot(view["legs"], until, active, identity)
        else:
            snap, revision = retained
            if evidence.revision != revision or self._clock() < snap.now:
                return None
            # Keep the original producer and its authority. Only the end of
            # heartbeats may be excused, never a new run or a revoked source.
            avail = self.hub._available(snap.owners, self._clock())
            for pair in snap.owners:
                old, new = snap.avail.get(pair), avail.get(pair)
                if new != old and not (old and new and old[0] is None and old[1] == new[1]
                                       and (new[0] == "producer_bye" or (new[0] or "").startswith("producer_silent:"))):
                    return None
        if snap is None:
            return None
        sb, _, native = active
        members = native if native is not None else sb.event.identity_proof.native
        deadline = view["event"]["start"]
        for leg, scanned in zip(view["legs"], sb.legs, strict=True):
            bk, fid, mid, sid = _leg_key(leg, "fixture")
            hit = snap.current(bk, leg["source"], fid, mid)
            if (not hit or hit[2] != scanned.quote.continuity
                    or not leg.get("family") or self.hub.family(bk)["family"] != leg["family"]):
                return None
            fx = hit[0]
            head = bridge.native_event(fx, bk, leg["source"])
            if (fx.live or fx.identity_conflict or bridge._fixture_reason(fx, snap.now)
                    or fx.sport != leg.get("sport") or head is None or head.identity_conflict or head.id not in members
                    or confidence.header_key(head) != confidence.header_key(members[head.id])
                    or head.esport_game != members[head.id].esport_game or fx.start != leg["native_start"]):
                return None
            # Keep source health, semantic uniqueness, suspension and single-bet
            # restrictions. Only the market's quote age is irrelevant to v2.
            markets = [m for m, _, why, _ in bridge._decide(fx, snap.now)
                       if m.id == mid and why in (None, "stale")]
            if len(markets) != 1:
                return None
            market, = markets
            selections = [s for s in market.selections if s.id == sid]
            if (market.type_id != leg.get("type_id") or _sem_dict(market.semantics) != leg.get("semantics")
                    or market.extra.get("dc_1x2_contradiction") or len(selections) != 1):
                return None
            sel, = selections
            if (not sel.offered or selection_min_multiple(sel) > 1 or sel.price != leg["price"]
                    or not sel.role or sel.role != leg["native_role"]
                    or (fx.name, market.name, sel.name) != (
                        leg["event_name"], leg["market_name"], leg["selection_name"])):
                return None
            deadline = min(deadline, fx.start)
            if retained is None and hit[1] is not None:
                deadline = min(deadline, hit[1])
        # A pair may have been vetoed during Fleet I/O. A changed registry
        # also invalidates the diagnostic rating until the next scan.
        if (evidence_snapshot(now=self._clock()).revision != evidence.revision
                or native is not None and evidence.revision != lane._diagnostic_revision):
            return None
        return snap, identity, deadline, evidence.revision

    def _notify_pilot_dispatcher(self, *, before_revalidation=False) -> bool:
        """Return False only when the scan should defer the legacy notification."""
        disp = getattr(self, "pilot_dispatcher", None)
        if disp is None:
            return True
        v2 = self._pilot_v2_enabled(disp)
        if before_revalidation and v2 is False:
            return False
        try:
            with self._lock:
                if self.pilot_dispatcher is not disp:
                    return True
                lane = self.lanes.get("A")
                self._pilot_snapshot_seq = getattr(self, "_pilot_snapshot_seq", 0) + 1
                seq = self._pilot_snapshot_seq
                revalidator = self.revalidator
                worker = getattr(self, "_worker_id", 0)
                run = self._current_run_id_locked()
                dispatched_at = float(self._clock())
                opps, scanned = [], {}
                if lane and self.running and not self._archive_ram_blocked():
                    if v2 is False:
                        opps = lane.view(True, history_ctx={}, pilot_only=True)
                    elif v2 and revalidator is not None and not self._worker_stopping:
                        for key, active in lane._active.items():
                            row = lane.opps[key]
                            status = self._pilot_candidate_status(row, revalidator.state_for(key))
                            if not self._pilot_candidate(row, active, status, dispatched_at):
                                continue
                            scanned[key] = active
                            view = _clone_opp(row)
                            view.update(pilot_policy="pilot_policy/v2", group_key=_history_group_key(row),
                                        actionable=False, publication_verified=False, allocation=None,
                                        confirmed_at=None, revalidation={"status": status})
                            opps.append(view)
                owners = {o["key"]: (o, _opp_fingerprint(lane.opps[o["key"]])) for o in opps}
                orientations = {key: tuple(active[0].event.orient.get(f"{leg.bookmaker}:{leg.quote.ref}")
                                           for leg in active[0].legs) for key, active in scanned.items()}
                previous = getattr(self, "_pilot_present", {}) if getattr(self, "_pilot_v2", False) is v2 else {}
                self._pilot_v2 = v2
                present = self._pilot_present = {
                    o["key"]: previous.get(o["key"], seq) for o in opps
                    if v2 or (o.get("revalidation") or {}).get("pilot") is True}
                for o in opps:
                    o["pilot_dispatched_at"] = dispatched_at

            # One dispatcher examines one candidate at a time. Retain only the
            # last successful point read, never the enclosing full Hub snapshot.
            retained = {}

            def check_current(key, guard_drain):
                # Read native offers outside the search lock, then fence manual replacements.
                from ..execution.pilot_settlement import publication_scope
                if key not in present or self._pilot_v2_enabled(disp) is not v2:
                    return False
                view, fingerprint = owners[key]
                if guard_drain and (not v2 or key not in retained):
                    return False
                if v2:
                    until = time.monotonic() + 1.0
                    current = self._pilot_candidate_current(lane, view, scanned[key], until,
                                                            retained=retained[key] if guard_drain else None)
                    if not current:
                        return False
                elif not revalidator.pilot_still_current(view["revalidation"]["legs"], self._clock()):
                    return False
                with (_alert_lock(self._lock, until) if v2 else self._lock) as acquired:
                    if (not acquired or not self.running or self.pilot_dispatcher is not disp
                            or getattr(self, "_worker_id", 0) != worker
                            or self.lanes.get("A") is not lane or self.revalidator is not revalidator
                            or self._archive_ram_blocked()):
                        return False
                    row = lane.opps.get(key)
                    lost_feed = (guard_drain and row and row["state"] == "invalid"
                                 and row.get("end_cause") in ("stream_unavailable", "eligibility")
                                 and key not in self._pilot_present and key not in lane._blocked_rows)
                    if (not row or not lost_feed and (row["state"] != "active"
                                                       or self._pilot_present.get(key) != present[key])
                            or row.get("active_since") != view.get("active_since") or row.get("live")
                            or _opp_fingerprint(row) != fingerprint
                            or publication_scope(row) != publication_scope(view)
                            or any(row.get(k) != view.get(k) for k in (
                                "identity_verified", "identity_valid_until",
                                "klass", "pending_recheck", "identity_provisional"))):
                        return False
                    # A forced revalidation can revoke a proof without publishing a new snapshot.
                    if revalidator is None:
                        return False
                    if v2:
                        active = scanned[key] if lost_feed else lane._active.get(key)
                        snap, identity, deadline, revision = current
                        if (not active or self._worker_stopping or self._current_run_id_locked() != run
                                or tuple(active[0].event.orient.get(f"{leg.bookmaker}:{leg.quote.ref}")
                                         for leg in active[0].legs) != orientations[key]
                                or any(row.get(k) != view.get(k) for k in ("legs", "match_confidence", "profit"))
                                or any(a.quote.continuity != b.quote.continuity
                                       for a, b in zip(active[0].legs, scanned[key][0].legs, strict=True))
                                or not self._alert_snapshot_current(snap, until, active, identity, wait=True,
                                                                    retained=guard_drain)):
                            return False
                        status = self._pilot_candidate_status(row, revalidator.state_for(key))
                        now = self._clock()
                        if (now >= deadline or time.monotonic() >= until
                                or not guard_drain and not self._alert_heartbeats_current(snap.avail, now)
                                or not self._pilot_candidate(view if lost_feed else row, active, status, now)):
                            return False
                        if not guard_drain:
                            retained.clear()
                            retained[key] = snap, revision
                        return True
                    rv = revalidator.state_for(key)
                    prior = view["revalidation"]
                    if (rv["status"] in ("refreshing", "invalidated")
                            or any(rv.get(k) != prior.get(k) for k in (
                                "generation", "status", "episode_since", "fingerprint", "completed_at"))):
                        return False
                    now = self._clock()
                    if view["publication_verified"]:
                        return lane._publication_proof(row, rv, rv.get("allocation"), now=now)
                    if rv["status"] == "estimated":
                        return lane._estimated_live(row, rv, running=True, row_now=now)
                    return lane._current_proof(row, rv, rv.get("allocation"), now=now)

            def is_current(key, *, guard_drain=False):
                try:
                    return check_current(key, guard_drain)
                except Exception as exc:
                    log.warning("Pilot snapshot unavailable: %s", type(exc).__name__)
                    return False

            if v2:
                # The dispatcher's copy must not share mutable evidence with the fence.
                opps = [_clone_opp(o) for o in opps]
                for o in opps:
                    o["stake"] = None
                    for leg, orientation in zip(o["legs"], orientations[o["key"]], strict=True):
                        leg["stake"] = None
                        leg["native_orientation"] = orientation
            disp.notify_opportunities(opps, snapshot_seq=seq, is_current=is_current)
        except Exception as exc:  # noqa: BLE001
            log.warning("Pilot dispatcher notify zlyhal: %s", type(exc).__name__)
        return True

    @staticmethod
    def _alert_streams(store, bk, targets, now):
        """Under the store lock, include every target copy, even unusable LIVE copies."""
        streams = {}
        for src in store.sources(bk, now, fixtures=False):
            fixtures = tuple(fx for fid in targets
                             if (fx := store.entry_fixture(bk, src.source, fid)) is not None)
            if fixtures:
                tokens = {fx.id: hit[2] for fx in fixtures
                          if (hit := store.fixture(bk, src.source, fx.id, now)) is not None}
                revisions = {fx.id: store.track_content(bk, src.source, fx.id) for fx in fixtures}
                streams[src.source] = replace(src, fixtures=fixtures, fixture_tokens=tokens, fixture_revisions=revisions)
        return streams

    def _alert_identity(self, active, lane, lanes, evidence, cleared, now, *, snap=None, seen=None) -> bool:
        """Under the store lock, repeat the scan's identity verdict from the native header index.

        A rival can have an ID outside the queued legs. `seen` collects the
        streams of all candidates; `snap` then drops the unavailable ones.
        """
        def usable(pair):
            if pair not in snap.owners:
                return True  # appeared after the producer read, so it cannot be excused
            state, owners = snap.avail.get(pair), self.hub._mirrored(*pair)
            return len(owners) == 1 if state is None else state[0] is None and len(owners) <= 1

        def lookup(*args, books=lanes, **kwargs):
            for name in books:
                for book, source, fx in lanes[name].store.identity_candidates(*args, **kwargs):
                    if seen is not None:
                        seen[book, source] = None
                    elif not usable((book, source)):
                        continue
                    yield book, source, fx

        sb, _, native = active
        if native is None:
            return (verify_event_group(sb.event, evidence)
                    and current_cohort(sb.event, evidence, now, lookup,
                                       spelling=bool(lane.params.get("spelling_tolerance", True))))

        # A diagnostic pair has no proof. Put every other header of its books
        # through the scan's own ambiguity rules, one at a time to stay linear.
        books = {event.identity_source[0]: event.identity_source[0] for event in native.values()}
        members, resolved = [[event] for event in native.values()], SimpleNamespace(confirmed=(), decisions=())

        def paired(**rival):
            plan = confidence.candidates(members, evidence, resolved, books, now, rules=lane.rules, **rival)
            return any(set(ids) == native.keys() for ids, _ in plan.groups)

        if not paired():
            return False
        for event in native.values():
            for book, source, fx in lookup(event.sport, event.live, event.native_start, event.refs.values(),
                                           now, books=books, window_sec=lane.rules.index_window(event.sport)):
                head = bridge.native_event(fx, book, source)
                if head is None:
                    if not paired(incomplete=[(book, source, fx)]):
                        return False
                    continue
                key = evidence.revision, source, confidence.header_key(head)
                if key not in cleared:
                    if not paired(witnesses=[head]):
                        return False
                    cleared.add(key)
        return True

    def _alert_snapshot(self, legs, until, active, identity) -> Snapshot | None:
        """Use Hub authority for just these fixtures, including competing streams.

        Hub.snapshot() can inherit an enclosing scan's old Check. A full new
        snapshot would also index every fixture of each participating book.
        """
        targets = {}
        for leg in legs:
            targets.setdefault(leg["bookmaker"], set()).add(leg["fixture"])
        rivals = {}
        with _alert_lock(self.hub._stores_lock, until) as acquired:
            if not acquired:
                return None
            with _alert_lock(self.hub._lock, until) as acquired:
                if not acquired or not targets.keys() <= self.hub._lanes.keys():
                    return None
                lanes = dict(self.hub._lanes)
            now = self._clock()
            views = {bk: tuple(self._alert_streams(lanes[bk].store, bk, fixtures, now).values())
                     for bk, fixtures in targets.items()}
            identity(active, lanes, now, seen=rivals)
        pairs = list(dict.fromkeys([(bk, src.source) for bk, streams in views.items() for src in streams] + [*rivals]))
        avail = self.hub._available(pairs, self._clock())  # Fleet I/O outside shared locks
        owners = {pair: self.hub._mirrored(*pair) for pair in pairs}
        return Snapshot(now, views, owners, avail, lanes)

    @staticmethod
    def _alert_producers(avail):
        # A silent producer's reason contains a changing elapsed time.
        return {pair: (state[0] is None, state[1]) for pair, state in avail.items() if state is not None}

    def _alert_heartbeats_current(self, avail, now):
        """Recheck only Fleet's in-memory state after producer and policy I/O."""
        for (book, source), state in avail.items():
            if state is None or state[0] in ("producer_removed", "bookmaker_not_allowed"):
                continue
            # Fleet.available sampled `now` before reading the producer file.
            # Resolve only the target instance; never scan all producers/streams.
            instances = self.hub.fleet.instances
            *owner, native = source.split("/", 2)
            inst = instances.get(tuple(owner)) if owner else (
                next(iter(instances.values())) if len(instances) == 1 else None)
            stream = inst.streams.get((book, native)) if inst else None
            ready = (stream is not None and stream.run == inst.run and not inst.bye
                     and inst.last_seen is not None and now - inst.last_seen <= STALE_SEC)
            if ready != (state[0] is None):
                return False
        return True

    def _alert_snapshot_current(self, snap: Snapshot, until, active, identity, *, wait, retained=False) -> bool | None:
        """Fence updates during authority resolution or a wait for the search lock.

        A source cursor also advances on unrelated matches. Compare each target
        across all streams, including absent copies. Tracked revisions catch
        price changes and reversals; continuity catches interruptions.
        Rival fixtures have other IDs, so look them up again as well.
        Only a busy lock can return None and permit another external read.
        """
        with _alert_lock(self.hub._stores_lock, until, wait=wait) as acquired:
            if not acquired:
                return None
            # A new book can now carry a conflicting audited reference. Copy
            # the lane map under the shared store lock so even a newly created
            # lane cannot receive data between this read and the identity check.
            with _alert_lock(self.hub._lock, until, wait=wait) as acquired:
                if not acquired:
                    return None
                lanes = dict(self.hub._lanes)
            now = self._clock()
            for bk, streams in snap.views.items():
                if lanes.get(bk) is not snap.lanes[bk]:
                    return False
                store = lanes[bk].store
                targets = {fx.id for stream in streams for fx in stream.fixtures}
                # During Guard drain only, compare the live store against the
                # admitted content at its original source TTL. Identity uses now.
                current = self._alert_streams(store, bk, targets, snap.now if retained else now)
                if len(current) != len(streams):
                    return False
                for old in streams:
                    new = current.get(old.source)
                    if (new is None or old.epoch != new.epoch or old.usable != new.usable
                            or snap.owners[bk, old.source] != self.hub._mirrored(bk, old.source)
                            or (old.usable and new.deadline < old.deadline)
                            or new.fixture_tokens != old.fixture_tokens
                            or new.fixture_revisions != old.fixture_revisions):
                        return False
            return identity(active, lanes, now, snap=snap)

    @staticmethod
    def _market_only(fx, market):
        return (fx.complete and not fx.extra.get("partial_overview")
                and market.extra.get("partial_source") is None
                and not any("confirmed_at" in s.extra or "cdp" in s.extra for s in market.selections))

    def _market_deadlines(self, initial, until):
        """Bind unstamped markets to the original proof while queueing the alert.

        A missing selection timestamp can also mean the refresh ACK lacked
        detail. Only allow market-only evidence observed at the proof time.
        """
        rv = initial["revalidation"]
        deadlines = {}
        if not isinstance(self.hub, Hub):
            return deadlines
        for proof in rv["legs"]:
            if proof.get("selection_confirmed_at") is not None:
                continue
            bk, fid, mid, sid = key = _leg_key(proof, "fixture_id")
            lane = self.hub.lane(bk, create=False)
            if lane is None:
                continue
            with _alert_lock(self.hub._stores_lock, until) as acquired:
                if not acquired:
                    return {}
                hit = lane.store.fixture(bk, proof["source"], fid, self._clock())
            if not hit or hit[2] != proof["continuity"]:
                continue
            fx, end, _ = hit
            market = next((m for m in fx.markets if m.id == mid), None)
            if not market or market.status != OPEN or not self._market_only(fx, market):
                continue
            at, _ = market_confirmed_at(fx, market, strict=True)
            if (at is not None and at == proof["confirmed_at"] and
                    any(s.id == sid and s.offered and s.price == proof["price"]
                        and s.role == proof["native_role"] for s in market.selections)):
                deadlines[key] = min(end, fx.start, at + (market.max_age or fx.max_age))
        return deadlines

    def _alert_offer_deadline(self, view, proofs, revalidator, snap, market_deadlines) -> float | None:
        """Check native offers and retain their earliest expiry through the final lock wait."""
        now = self._clock()
        deadline = math.inf
        for leg in view["legs"]:
            key = _leg_key(leg, "fixture")
            proof = proofs[key]
            if (not leg.get("source") or leg["source"] != proof["source"]
                    or leg["outcome"] != proof["outcome"]):
                return None
            bk, src, fid, mid = leg["bookmaker"], leg["source"], leg["fixture"], leg["market_id"]
            hit = (snap.current(bk, src, fid, mid) if snap is not None
                   else self.hub.current_fixture(bk, src, fid, now, market_id=mid))
            if not hit or hit[2] != proof["continuity"]:
                return None
            if hit[1] is not None:
                deadline = min(deadline, hit[1])
            fx = hit[0]
            if fx.live or fx.identity_conflict or bridge._fixture_reason(fx, now):
                return None
            until = _num(proof.get("native_valid_until"))
            if until is None:
                return None
            deadline = min(deadline, until)
            market = next((m for m in fx.markets if m.id == mid), None)
            if (not market or market.status != OPEN or market.type_id != leg.get("type_id")
                    or _sem_dict(market.semantics) != leg.get("semantics")):
                return None
            if snap is not None and not any(m.id == mid and key and not why
                                            for m, key, why, _ in bridge._decide(fx, now)):
                return None
            sel = next((s for s in market.selections if s.id == leg["selection_id"]), None)
            if (not sel or not sel.offered or selection_min_multiple(sel) > 1 or sel.price != leg["price"]
                    or sel.role != proof["native_role"] or sel.role != leg.get("native_role")):
                return None
            # The settlement verdict was derived from these native labels, not only from IDs.
            if snap is not None and (
                    (fx.name, market.name, sel.name) != tuple(
                        leg.get(k) for k in ("event_name", "market_name", "selection_name"))
                    or leg.get("tipsport_total_pair") and market.extra.get("tipsport_total_pair") is not True):
                return None
            at, _ = market_confirmed_at(fx, market, strict=True)
            if at is None or not proof["confirmed_at"] <= at <= now + revalidator.policy.clock_ahead_sec:
                return None
            prior = proof.get("selection_confirmed_at")
            stamp = selection_stamp(sel)
            if prior is not None or stamp is not None:
                if stamp is None or not max(prior or at, at) <= stamp <= now:
                    return None
            elif snap is not None or at > proof["confirmed_at"]:
                # The newer market cannot renew a proof or cover a retained selection.
                if not self._market_only(fx, market) or (snap is not None and key not in market_deadlines):
                    return None
                at = proof["confirmed_at"]
            # The replacement can have a longer max_age, even at the same
            # timestamp or with newly added selection receipts.
            if key in market_deadlines:
                deadline = min(deadline, market_deadlines[key])
            deadline = min(deadline, fx.start, at + (market.max_age or fx.max_age))
            if view.get("max_age"):
                deadline = min(deadline, at + view["max_age"])
        return deadline

    def _alert(self, key: str, episode=None) -> None:
        """Telegram pre aktuálne preverené PREMATCH kurzy. Volá sa výlučne mimo _lock."""
        alerter = getattr(self, "telegram_alerter", None)
        if episode is None or alerter is None or not getattr(alerter, "enabled", False):
            return
        # A single budget includes admission, queueing and all attempts. The
        # feed clock is independent and can stand still even during contention.
        decision_until = time.monotonic() + 1.0
        with _alert_lock(self._lock, decision_until) as acquired:
            if not acquired:
                return
            lane, revalidator, worker = self.lanes.get("A"), self.revalidator, self._worker_id
            run = self._current_run_id_locked()
        if lane is None or revalidator is None:
            return

        def refresh(_):
            with _alert_lock(self._lock, decision_until) as acquired:
                if not acquired:
                    return None
                row = lane.opps.get(key)
                if not row or not self.running or self.lanes.get("A") is not lane:
                    return None
                frozen = copy.copy(lane)
                frozen.opps = {key: _clone_opp(row)}
            # Lane.view reads history. Keep that I/O off the search lock.
            return _clone_opp(frozen.view(True)[0])

        def verify_offer(view, read_policy):
            prior = view["revalidation"]
            proofs = {_leg_key(p, "fixture_id"): p for p in prior["legs"]}
            if prior.get("force_fresh") and any(
                    p.get("status") != "refreshed" or p["confirmed_at"] < prior["requested_at"]
                    for p in proofs.values()):
                return False
            if (prior.get("force_fresh") or market_deadlines) and any(
                    prior.get(k) != initial["revalidation"].get(k)
                    for k in ("generation", "requested_at", "completed_at", "legs")):
                return False
            window = "manual_review_until" if prior["status"] == "estimated" else "actionable_until"
            stop_at = min(decision_until, time.monotonic() + (view[window] - self._clock()))
            snap, evidence, cleared = None, None, set()

            def identity(active, lanes, now, **view):  # with the latest registry read
                return self._alert_identity(active, lane, lanes, evidence, cleared, now, **view)

            if isinstance(self.hub, Hub):
                evidence = evidence_snapshot(now=self._clock())
                with _alert_lock(self._lock, stop_at) as acquired:
                    scanned = lane._active.get(key) if acquired else None
                if scanned is None:
                    return False
                snap = self._alert_snapshot(view["legs"], stop_at, scanned, identity)
                if snap is None:
                    return False
            deadline = self._alert_offer_deadline(view, proofs, revalidator, snap, market_deadlines)
            if deadline is None:
                return False
            # Only tighten the worker's private copy. Telegram applies its
            # configured minimum to this window at the final clock read.
            view[window] = min(view[window], deadline)
            stop_at = min(stop_at, time.monotonic() + (deadline - self._clock()))

            def current_locked(*, wait):
                row = lane.opps.get(key)
                if (not self.running or self._worker_stopping or self._worker_id != worker
                        or self._current_run_id_locked() != run or self.lanes.get("A") is not lane
                        or self._archive_ram_blocked()
                        or self.revalidator is not revalidator or self.telegram_alerter is not alerter
                        or not row or any(row.get(k) != view.get(k) for k in (
                            "state", "live", "active_since", "identity_verified",
                            "identity_provisional", "settlement", "settlement_status", "settlement_tiers",
                            "settlement_risk_codes",
                            "klass", "pending_recheck", "event", "market", "publication_verified"))):
                    return False
                # A resync between _check and revalidation can give the same IDs and
                # prices a new token. Bind the proof to the original scan as well.
                active = getattr(lane, "_active", {}).get(key)
                if snap is not None and not active:
                    return False
                # state() can renew the same active identity. Keep the formatted
                # view's earlier limit and reject any shortening or unbacked edit.
                if row.get("identity_valid_until") != view.get("identity_valid_until"):
                    until = _num(row.get("identity_valid_until"))
                    previous = _num(view.get("identity_valid_until"))
                    if (not active or until is None or previous is None or until < previous
                            or until != active[0].identity_valid_until):
                        return False
                if active and any(l.quote.continuity is None
                                  or l.quote.continuity != proofs[_leg_key(v, "fixture")]["continuity"]
                                  for l, v in zip(active[0].legs, view["legs"], strict=True)):
                    return False
                rv = revalidator.state_for(key)
                if any(rv.get(k) != prior.get(k) for k in (
                        "generation", "status", "episode_since", "fingerprint", "requested_at", "completed_at", "legs",
                        "allocation", "force_fresh", "quotes_fresh", "guarantee_verified")):
                    return False
                if snap is not None:
                    same = self._alert_snapshot_current(snap, stop_at, active, identity, wait=wait)
                    if not same:
                        return same
                now = self._clock()
                if now >= view[window] or time.monotonic() >= stop_at:
                    return False
                if not wait and producers and not self._alert_heartbeats_current(available, now):
                    return False
                if published or view["publication_verified"]:
                    return lane._publication_proof(row, rv, rv.get("allocation"), now=now)
                if rv["status"] == "estimated":
                    return lane._estimated_live(row, rv, running=True, row_now=now)
                return lane._current_proof(row, rv, rv.get("allocation"), now=now)

            producers = self._alert_producers(snap.avail) if snap is not None else {}
            # Only contention can retry. Keep the original snapshot, tokens and
            # deadline; a withdrawal or an observed change is terminal.
            for attempt in range(3):
                with _alert_lock(self._lock, stop_at) as acquired:
                    if not acquired or not current_locked(wait=True):
                        return False
                # Neither policy nor Fleet file I/O may hold shared locks.
                if producers:
                    if time.monotonic() >= stop_at:
                        return False
                    available = self.hub._available(snap.owners, self._clock())
                    if self._alert_producers(available) != producers:
                        return False
                if time.monotonic() >= stop_at or not read_policy(
                        stop_at=stop_at, recheck_limits=bool(producers or attempt)):
                    return False
                if snap is not None:
                    evidence = evidence_snapshot(now=self._clock())
                # If a writer intervenes, wait within the same budget and
                # repeat the external reads before attempting the final check.
                with _alert_lock(self._lock, stop_at, wait=False) as acquired:
                    if acquired:
                        same = current_locked(wait=False)
                        if same is not None:
                            return same
            return False

        try:
            initial = refresh(key)
            if not initial:
                return
            published = initial["publication_verified"]
            market_deadlines = self._market_deadlines(initial, decision_until)
            alerter.notify(initial, refresh=refresh, episode=episode, verify_offer=verify_offer,
                           decision_until=decision_until)
        except Exception as exc:  # noqa: BLE001
            log.warning("Telegram alert zlyhal: %s", type(exc).__name__)

    def opportunity_snapshot(self, key: str) -> dict | None:
        with self._lock:
            row = self.opps.get(key)
            return copy.deepcopy(row) if row and row.get("state") == "active" else None

    # spätná kompatibilita: produkčná dráha A

    @property
    def opps(self) -> dict:
        return self.lanes["A"].opps

    @property
    def last_counts(self) -> dict:
        return self.lanes["A"].last_counts

    @property
    def last_run(self):
        return self.lanes["A"].last_run

    def _set_worker_owner(self, thread: threading.Thread | None) -> int:
        """Nastaví ownera nového workera (volať pod _lock)."""
        self._worker_seq = int(getattr(self, "_worker_seq", 0) or 0) + 1
        self._worker_owner = thread
        self._worker_id = self._worker_seq
        return self._worker_id

    def _claim_worker_retiring_locked(self) -> bool:
        """(volať pod _lock) worker -> retiring pred cleanupom/wake."""
        self._worker_stopping = True
        return True

    def _current_run_id_locked(self) -> str:
        run = getattr(getattr(self, "compare", None), "run", None)
        return str(run.get("id")) if isinstance(run, dict) and run.get("id") else "-"

    def _callback_claim_locked(self, reval: dict) -> tuple[int, str]:
        tagged_run = reval.get("run_id")
        tagged_worker = reval.get("worker_id")
        # Explicitný immutable pár má prednosť — žiadne odvodenie z aktuálneho workera.
        if (isinstance(tagged_run, str) and tagged_run
                and isinstance(tagged_worker, (int, float)) and not isinstance(tagged_worker, bool)):
            return (int(tagged_worker), tagged_run)
        if isinstance(tagged_run, str) and tagged_run:
            return (int(getattr(self, "_worker_id", 0) or 0), tagged_run)
        key = str(reval.get("opp_key") or reval.get("key") or "")
        mapped = (getattr(self, "_reval_runs", {}) or {}).get(key)
        return (int(getattr(self, "_worker_id", 0) or 0), str(mapped or self._current_run_id_locked()))

    def _owns_callback_locked(self, claim: tuple[int, str]) -> bool:
        if claim[0] != int(getattr(self, "_worker_id", 0) or 0):
            return False
        # Bez explicitného claimu: aktuálny beh prijímame vždy. Pôvodný beh po
        # pauze/fatal (worker retiring, žiadny successor) tiež — je to neskorý
        # inflight callback, nie demotácia successorа.
        if claim[1] == self._current_run_id_locked():
            return True
        return bool(getattr(self, "_worker_stopping", False)) and not getattr(self, "running", False)


    # ---------------------------------------------------------- archive outbox
    # Produkčný bootstrap vždy injektuje ArchiveWriter: všetky zápisy idú
    # cez neho (durably outbox; periodický flush/retry vlastní procesný bootstrap, nie arb worker).
    # tu NEdrží druhú frontu/replay; bez writera (priame testy) sa píše
    # priamo do history a chyba propaguje úprimne — worker ju ošetrí ako
    # fatálnu (running=False + error + cleanup), nič sa ticho nezahodí.
    def _archive_sink(self):
        return getattr(self, "archive_writer", None) or getattr(self, "history", None)

    def _archive_write(self, rows) -> bool:
        sink = self._archive_sink()
        if sink is None:
            return False
        applied = sink.write(rows)
        if applied is False and getattr(self, "archive_writer", None) is None:
            raise OSError("disk_paused: priamy zápis histórie zamietnutý (False), nič sa neuložilo")
        return bool(applied)

    def _archive_save_run(self, record) -> bool:
        sink = self._archive_sink()
        if sink is None:
            return False
        applied = sink.save_run(record)
        if applied is False and getattr(self, "archive_writer", None) is None:
            raise OSError("disk_paused: priamy save_run histórie zamietnutý (False), nič sa neuložilo")
        return bool(applied)

    def _archive_ram_blocked(self) -> bool:
        """Dvojitá porucha: writer drží len RAM payloady (ram_pending>0) —
        ďalšia práca by len rástla volatilná fronta. Durably pending (obyčajný
        výpadok DB) blokovanie nespúšťa. Lacná cesta cez writer.ram_pending
        property (bez COUNT(*)); nečitateľný stav = FAIL-CLOSED (True)."""
        writer = getattr(self, "archive_writer", None)
        if writer is None:
            return False
        try:
            v = getattr(writer, "ram_pending", None)
            if v is not None:
                return int(v() if callable(v) else v) > 0
            return int(writer.health().get("ram_pending") or 0) > 0
        except Exception as e:  # noqa: BLE001 - nečitateľný archiv stav nikdy fail-open
            log.error("archiv health nečitateľný — ram gate fail-closed: %s: %s", type(e).__name__, e)
            return True

    def _require_archive_admission(self, what: str) -> None:
        """RAM gate pred KAŽDÝM efektom mutácie (súbor/revizia/_sync/override/queue/lane):
        blokované = ArchiveMutationBlocked (HTTP 409), žiadny efekt sa nesmie stať."""
        if self._archive_ram_blocked():
            raise ArchiveMutationBlocked(
                f"archív len v RAM (dvojitá porucha) — {what} odmietnuté, kým sa RAM nedrainuje/perzistuje")

    @contextlib.contextmanager
    def _admitted(self, what: str):
        """Atómová admission: volajúci MUSÍ držať _lock (hierarchia _lock → writer).

        S writerom drží writer._lock cez celý efekt: flip do RAM (worker submit/
        flush) nemôže kontrolu ram==0 predbehnúť počas efektu. Bez writera (priame
        testy) je _lock jediný zámok — kontrola je bodová, vráti nullcontext.
        Nečitateľný writer = fail-closed (ArchiveMutationBlocked)."""
        writer = getattr(self, "archive_writer", None)
        if writer is None:
            with contextlib.nullcontext():
                yield
            return
        try:
            guard = writer.admission(what)
        except Exception as e:  # noqa: BLE001 — writer bez admission(): fail-closed
            log.error("archiv admission nedostupná — fail-closed: %s: %s", type(e).__name__, e)
            raise ArchiveMutationBlocked(
                f"archív len v RAM (dvojitá porucha) — {what} odmietnuté, kým sa RAM nedrainuje/perzistuje") from e
        with guard:
            yield

    def _archive_health(self) -> dict:
        """state()['archive_writer'] kontrakt. Writer health sa propaguje vrátane
        reserve_paused/counts_known; neznáme počty (None) ostávajú None — nikdy 0.
        Bez writera: pending/ram/quarantine neexistujú → známe 0 (stav histórie)."""
        writer = getattr(self, "archive_writer", None)
        if writer is not None:
            h = writer.health()
            pending = h.get("pending_count", h.get("pending"))
            return {"status": str(h["status"]),
                    "pending": None if pending is None else int(pending),
                    "ram_pending": int(h.get("ram_pending") or 0),
                    "db_pending": (None if h.get("db_pending") is None and "db_pending" in h
                                   else int(h["db_pending"]) if h.get("db_pending") is not None
                                   else max(0, int(pending or 0) - int(h.get("ram_pending") or 0))),
                    "counts_known": bool(h.get("counts_known", pending is not None)),
                    "reserve_paused": bool(h.get("reserve_paused", False)),
                    "disk_free_mb": h.get("disk_free_mb"),
                    "min_free_mb": h.get("min_free_mb"),
                    "quarantined": (None if h.get("quarantined") is None and "quarantined" in h
                                     else int(h.get("quarantined") or 0)),
                    "last_error": h.get("last_error")}
        hist = getattr(self, "history", None)
        if hist is None:
            return {"status": "ok", "pending": None, "ram_pending": 0, "db_pending": None,
                    "counts_known": False, "reserve_paused": False, "disk_free_mb": None,
                    "min_free_mb": None, "quarantined": 0, "last_error": None}
        err = getattr(hist, "last_error", None) or getattr(self, "error", None)
        degraded = bool(getattr(hist, "disk_paused", False)) or bool(err)
        return {"status": "degraded" if degraded else "ok", "pending": 0,
                "ram_pending": 0, "db_pending": 0, "counts_known": True,
                "reserve_paused": bool(getattr(hist, "disk_paused", False)),
                "disk_free_mb": None, "min_free_mb": getattr(hist, "min_free_mb", None),
                "quarantined": 0, "last_error": str(err) if err else None}

    def _history_view(self) -> tuple[dict | None, dict]:
        """stats() histórie môže pri locked/corrupt DB hodiť sqlite3.Error —
        vtedy stats=None, ale archive_writer kontrakt ostáva viditeľný."""
        hist = getattr(self, "history", None)
        stats = None
        if hist is not None:
            try:
                stats = hist.stats()
            except Exception as e:  # noqa: BLE001 - pozorovateľnosť nesmie padnúť
                log.error("história arbitráže: stats() zlyhalo: %s", e)
                if getattr(self, "archive_writer", None) is None:
                    self.error = self.error or f"{type(e).__name__}: {e}"
        return stats, self._archive_health()

    def _on_revalidation_transition(self, reval: dict) -> None:
        # A completed job can lose its episode or fingerprint while fetching.
        # Archive/dispatch fences still apply. Keep its timings under the original
        # episode only, outside _lock and off the path to a fresh pilot snapshot.
        dispatcher = getattr(self, "pilot_dispatcher", None)
        try:
            if reval.get("status") != "superseded":
                self._apply_revalidation_transition(reval)
        finally:
            if dispatcher is not None:
                dispatcher.record_revalidation(reval)

    def _apply_revalidation_transition(self, reval: dict) -> None:
        """Trvalý zápis významného revalidation prechodu cez `history.write`.
        Jeden _lock cez fence+snapshot+enqueue+dedup commit: gate-stop/fatal
        close_all (tiež _lock) nemôže terminálnu dávku predbehnúť; run sa
        zachytí pri admission v tom istom zámku (neskorý callback po
        compare.end() patrí pôvodnému behu). Dedup sig sa registruje až po
        admission ACK — výnimka pred ACK retry toho istého sig povolí."""
        claim: tuple[int, str] | None = None
        _alert_key: str | None = None
        _alert_episode = None
        try:
            key = str(reval.get("opp_key") or reval.get("key") or "")
            if not key or (self._archive_sink() is None and getattr(self, "pilot_dispatcher", None) is None):
                return
            sig = (reval.get("status"), reval.get("confirmed_profit"), reval.get("completed_at"),
                   reval.get("episode_since"), reval.get("generation"))
            with self._lock:
                claim = self._callback_claim_locked(reval)
                if not self._owns_callback_locked(claim):
                    return
                lane_a = self.lanes.get("A")
                if lane_a is None or key not in lane_a.opps:
                    return
                cur = lane_a.opps[key]
                if cur.get("state") != "active":
                    return
                fp = str(reval.get("fingerprint") or "")
                if fp and not _proof_matches(cur, reval):
                    return
                ep_tag = _num(reval.get("episode_since"))
                ep_cur = _num(cur.get("active_since"))
                if ep_cur is None:
                    ep_cur = _num(cur.get("first_seen"))
                if ep_tag is not None and ep_cur is not None and ep_tag != ep_cur:
                    return
                gen = reval.get("generation")
                if fp and isinstance(gen, (int, float)):
                    # The scan's adopted result can lag a manual or background refresh.
                    current = self.revalidator.state_for(key) if self.revalidator is not None else {}
                    if current.get("generation") is None:
                        current = cur.get("revalidation") or {}
                    if current.get("generation") is not None and current["generation"] != gen:
                        return
                if self._reval_last.get(key) == sig:
                    return
                admitted_run = claim[1] or (getattr(self, "_reval_runs", {}) or {}).get(key) \
                    or (self.compare.run["id"] if self.compare.run else "-")
                opp = copy.deepcopy(cur)
                lane_obj = lane_a
                _now_asof = _num(reval.get("completed_at")) or _now_from_clock(self)
                _proved = bool(lane_obj._current_proof(
                    opp, reval, reval.get("allocation"), now=_now_asof,
                    live_deadline=lane_obj._live_deadline(opp, _now_asof) if opp.get("live") else None))
                clean = lane_obj._sanitize_reval(opp, reval, running=True,
                                                 row_now=_now_asof, proved=_proved)
                opp["revalidation"] = clean
                if clean.get("allocation") is not None:
                    opp["allocation"] = clean["allocation"]
                completed = reval.get("completed_at")
                if isinstance(completed, (int, float)):
                    opp["last_seen"] = max(float(opp.get("last_seen") or 0.0), float(completed))
                if _proved and clean.get("status") == "confirmed":
                    conf_ts = _num(completed) or _now_asof
                    if conf_ts is not None:
                        if cur.get("confirmed_at") is None:
                            cur["confirmed_at"] = conf_ts
                        opp["confirmed_at"] = cur.get("confirmed_at") or conf_ts
                _pub = lane_obj._publication_proof(opp, reval, reval.get("allocation"), now=_now_from_clock(self))
                opp["publication_verified"] = _pub
                cur["publication_verified"] = _pub
                meta = self._meta(lane_obj, lane_obj.last_input)
                try:
                    self._archive_write([("A", admitted_run, opp, meta)])
                except Exception as e:  # noqa: BLE001 - still under _lock: claim retiring only for current owner
                    log.error("zápis revalidation prechodu do histórie zlyhal: %s: %s", type(e).__name__, e, exc_info=True)
                    owner_thread = getattr(self, "_worker_owner", None) or getattr(self, "_thread", None)
                    live = owner_thread is not None and owner_thread.is_alive()
                    current_run = self._current_run_id_locked()
                    owns = claim[0] == int(getattr(self, "_worker_id", 0) or 0) \
                        and (claim[1] == current_run or not getattr(self, "running", False))
                    if owns and live:
                        self._claim_worker_retiring_locked()
                        self.error = f"{type(e).__name__}: {e}"
                        self.running = False
                        self._wake.set()
                    elif owns:
                        self.error = f"{type(e).__name__}: {e}"
                        self.running = False
                    return
                self._reval_last[key] = sig          # až po admission ACK
                if not opp.get("live") and ((_proved and reval.get("status") == "confirmed")
                        or (clean.get("status") == "estimated" and clean.get("quotes_fresh"))):
                    _alert_key = key                   # len kandidát; _alert až mimo zámku
                    _alert_episode = ep_cur
        except Exception as e:  # noqa: BLE001 - fence/snapshot errors outside the write: visible, never silent
            log.error("zápis revalidation prechodu do histórie zlyhal: %s: %s", type(e).__name__, e, exc_info=True)
            with self._lock:
                owner_thread = getattr(self, "_worker_owner", None) or getattr(self, "_thread", None)
                if owner_thread is not None and owner_thread.is_alive() \
                        and claim is not None and self._owns_callback_locked(claim):
                    self._claim_worker_retiring_locked()
                    self.error = f"{type(e).__name__}: {e}"
                    self.running = False
                    self._wake.set()
        # A failed/manual replacement must also withdraw the previous pilot snapshot.
        self._notify_pilot_dispatcher()
        if _alert_key is not None:
            self._alert(_alert_key, episode=_alert_episode)

    @property
    def runs(self) -> int:
        return self.lanes["A"].runs

    # ------------------------------------------------------------------ profily a behy porovnania

    def _sync(self, state: dict, now: float) -> None:
        """Dráhy podľa súboru profilov (pod zámkom alebo v konštruktore). Zmena = nový beh porovnania."""
        changes = []
        lanes = {}
        for key in ("A", "B"):
            if key == "B" and not state["compare"]["enabled"]:
                old = self.lanes.get("B")
                if old is not None:
                    changes += [("B", o) for o in old.close_all(now, "porovnanie A/B vypnuté", censored=True)]
                continue
            prof, old = state[STORE_KEY[key]], self.lanes.get(key)
            if old is not None and old.profile["digest"] == prof["digest"]:
                old.profile = prof
                lanes[key] = old
            else:
                if old is not None:
                    changes += [(key, o) for o in old.close_all(
                        now, f"profil sa zmenil (v{old.profile['version']} → v{prof['version']})", censored=True)]
                lanes[key] = Lane(self, key, prof)
        self._finish(changes, None)            # ešte so starými dráhami: história nesie pôvodnú verziu profilu
        self.lanes = lanes
        if self.compare.run is not None and state["revision"] != self._state_rev:
            self._end_run(now)
            self._begin_run(state, now)
        self._state_rev = state["revision"]

    def _begin_run(self, state: dict, now: float) -> None:
        with self._stats_lock:
            self.compare.begin(state, now, list(self.lanes))
        self._save_run(now, force=True)

    def _end_run(self, now: float) -> None:
        with self._stats_lock:
            record = self.compare.end(now)
        if record is not None:
            self._archive_save_run(record)

    def _save_run(self, now: float, force: bool = False) -> None:
        if (self.history is None and getattr(self, "archive_writer", None) is None) or \
                (not force and now - self._saved_run < RUN_SAVE_SEC):
            return
        with self._stats_lock:
            record = self.compare.record(now)
        if record is not None:
            self._archive_save_run(record)
        self._saved_run = now

    def _meta(self, lane: Lane, input_info: dict | None) -> dict:
        run = self.compare.run
        return {"lane": lane.key, "profile": profile_label(lane.profile),
                "config_revision": run["config_revision"] if run else self.profiles.state["revision"],
                "input": input_info or {"seq": None, "digest": None, "at": None}}

    def _finish(self, changes: list[tuple[str, dict]], input_info: dict | None, *, write: bool = True) -> list:
        """Ukončené výskyty do štatistík životnosti, všetky zmeny do histórie (obe dráhy oddelene).
        Preliminary (blocked pred active) riadky idú LEN do histórie — nikdy do `compare.closed`
        životných štatistík (neboli nikdy aktívne) a nikdy nie sú akčné.
        UŽ ODOVDENÝ batch sa enqueue vždy celý (žiadna strata objavov z
        prijatého ticku/concurrent callbacku) — RAM gate bráni odvodzovaniu
        nových zmien na vstupných cestách (worker tick, _state revalidate,
        nové triggery/manuálne sync), nie tu a nie pre už prijaté callbacky.
        Volať pod tým istým _lock ako zmenu: beh, profil aj živé riadky sa inak dovtedy môžu
        vymeniť a zápis by dostal cudzí beh. `write=False` vráti nemenné riadky a volajúci ich
        zapíše po uvoľnení _lock; oneskorený riadok potom novší stav neprepíše, lebo história
        uzavretý výskyt ani novší `last` nemení."""
        rows: list = []
        if not changes:
            return rows
        dispatcher = getattr(self, "pilot_dispatcher", None)
        if dispatcher is not None:
            for key, opp in changes:
                if (key == "A" and opp["state"] == "invalid" and opp.get("invalid_at") is not None
                        and not opp.get("preliminary") and not opp.get("live")):
                    try:
                        enqueue = getattr(dispatcher, "enqueue_ended", None)
                        if enqueue is not None:
                            enqueue(opp)
                    except Exception as exc:
                        log.warning("Pilot episode enqueue failed: %s", type(exc).__name__)
        with self._stats_lock:
            for key, opp in changes:
                if opp["state"] != "active" and not opp.get("preliminary"):
                    self.compare.closed(key, opp)
            run = self.compare.run["id"] if self.compare.run else "-"
        if self.history is not None or getattr(self, "archive_writer", None) is not None:
            for key, opp in changes:
                lane = self.lanes.get(key)
                meta = self._meta(lane, input_info if input_info is not None else lane.last_input) if lane else \
                    {"lane": key, "profile": None, "config_revision": None, "input": {"seq": None, "digest": None}}
                if meta["profile"] is None:
                    meta["profile"] = {"name": None, "version": None, "digest": None}
                rows.append((key, run, _clone_opp(opp), meta))
            if write:
                self._archive_write(rows)
        return rows

    def set_profile(self, lane: str, name: str, params: dict | None, preset: str | None = None) -> dict:
        if preset is not None and params is None:
            name, params = match_profiles.PRESETS[preset]
        with self._lock, self._admitted("zmena profilu"):
            state = (self.profiles.set_production if lane == "A" else self.profiles.set_shadow)(name, params, preset)
            self._sync(state, self._clock())
        return state

    def set_compare(self, enabled: bool | None = None, max_cpu_share: float | None = None) -> dict:
        with self._lock, self._admitted("zapnutie/vypnutie porovnania"):
            state = self.profiles.set_compare(enabled, max_cpu_share)
            self._sync(state, self._clock())
        return state

    def promote_check(self) -> dict:
        state, now = self.profiles.snapshot(), self._clock()
        reasons = []
        if not state["compare"]["enabled"] or "B" not in self.lanes:
            reasons.append("porovnanie A/B nie je zapnuté")
        if state["shadow"]["digest"] == state["production"]["digest"]:
            reasons.append("profil B je zhodný s produkciou")
        with self._stats_lock:
            rec = self.compare.record(now)
        evidence = None
        if rec is None or rec.get("comparison") is None:
            reasons.append("nebeží beh porovnania s aktuálnymi profilmi (spustite hľadanie)")
        else:
            la, lb, cmp = rec["lanes"]["A"], rec["lanes"]["B"], rec["comparison"]
            if cmp["common_inputs"] < PROMOTE_MIN_INPUTS:
                reasons.append(f"spoločných vstupov {cmp['common_inputs']} < {PROMOTE_MIN_INPUTS}")
            if lb["errors"]:
                reasons.append(f"tieň mal v behu {lb['errors']} chýb výpočtu")
            if lb["coverage"] is not None and lb["coverage"] < PROMOTE_MIN_COVERAGE:
                reasons.append(f"tieň spracoval len {lb['coverage']:.0%} vstupov produkcie")
            fa = la["labels"]["all"]["verified"]["fp"]
            fb = lb["labels"]["all"]["verified"]["fp"]
            if fb > fa:
                reasons.append(f"overené páry B majú viac chybných štítkov ako A ({fb} > {fa})")
            evidence = {"run": rec["id"], "common_inputs": cmp["common_inputs"], "coverage_b": lb["coverage"],
                        "labels": {"A": la["labels"]["all"], "B": lb["labels"]["all"]},
                        "opportunities": cmp["opportunities"], "matches": cmp["matches"]}
        if state["shadow"]["verified_digest"] != state["production"]["verified_digest"]:
            cons = self.consistency(state, now)
            if cons is None:
                reasons.append("súbor profilov nie je zdieľaný so scannerom (MATCH_PROFILES_FILE)")
            elif not cons["ok"]:
                reasons.append(f"scanner: {cons['reason']}")
        return {"ok": not reasons, "reasons": reasons, "evidence": evidence,
                "revision": state["revision"],
                "production_digest": state["production"]["digest"],
                "shadow_digest": state["shadow"]["digest"]}

    def promote(self) -> tuple[bool, dict]:
        if self._archive_ram_blocked():
            return False, {"ok": False,
                           "reasons": ["archív len v RAM (dvojitá porucha) — povýšenie odmietnuté, kým sa RAM nedrainuje/perzistuje"],
                           "evidence": None}
        check = self.promote_check()   # pomalé lookupy (snapshot/stats/scanner) PRED guardom
        if not check["ok"]:
            return False, check
        try:
            with self._lock, self._admitted("povýšenie profilu"):
                # Recheck pod admission: profily, RAM aj exact evidenced run.
                # Bežiaci beh sa po validácii nesmie vymeniť za iný; completed
                # run (record None po end) sa nepovýši bez nového behu — dôkaz
                # patrí pôvodnému behu, nie ľubovoľnému neskoršiemu.
                cur = self.profiles.snapshot()
                evidenced_run = (check.get("evidence") or {}).get("run")
                with self._stats_lock:
                    now_rec = self.compare.record(self._clock())
                current_run = now_rec.get("id") if isinstance(now_rec, dict) else None
                if (cur["revision"] != check["revision"]
                        or cur["production"]["digest"] != check["production_digest"]
                        or cur["shadow"]["digest"] != check["shadow_digest"]
                        or not evidenced_run or evidenced_run != current_run):
                    return False, {"ok": False,
                                   "reasons": ["profily/beh sa medzitým zmenili — povýšenie odmietnuté, zopakujte kontrolu"],
                                   "evidence": None}
                state = self.profiles.promote(json.dumps(check["evidence"], ensure_ascii=False, default=str))
                self._sync(state, self._clock())
        except ArchiveMutationBlocked:
            return False, {"ok": False,
                           "reasons": ["archív len v RAM (dvojitá porucha) — povýšenie odmietnuté, kým sa RAM nedrainuje/perzistuje"],
                           "evidence": None}
        return True, check

    def rollback(self) -> dict:
        with self._lock, self._admitted("rollback profilu"):
            state = self.profiles.rollback()
            self._sync(state, self._clock())
        return state

    def clear_history(self, lanes: list[str]) -> int:
        if self.history is None:
            raise ValueError("história príležitostí nie je zapnutá (chýba --history-dir)")
        writer = getattr(self, "archive_writer", None)
        if writer is None:
            with self._lock, self._admitted("vymazanie histórie"):
                return self.history.clear(lanes)
        return writer.clear(lanes)   # writer.clear recheckuje RAM/pending pod writer._lock

    def resource_summary(self) -> dict:
        """Ploché metriky dráh pre prevádzkový monitoring (`/api/ops` → quality.resources.processing)."""
        now = self._clock()
        with self._stats_lock:
            rec = self.compare.record(now)
        out = {"arb_running": self.running, "arb_shadow_enabled": "B" in self.lanes,
               "arb_shadow_paused": (self.guard.paused or "")[:64] or None}
        for key, lane in ((rec or {}).get("lanes") or {}).items():
            out[f"arb_{key.lower()}_cpu_share"] = lane["cpu"]["share"]
            out[f"arb_{key.lower()}_seconds_p50"] = lane["seconds"]["p50"]
            out[f"arb_{key.lower()}_lag_p50"] = lane["lag"]["p50"]
            out[f"arb_{key.lower()}_coverage"] = lane["coverage"]
        return out

    def consistency(self, state: dict, now: float) -> dict | None:
        if self.profiles.path is None:
            return None
        return match_profiles.consistency(state, match_profiles.read_ack(self.profiles.path), now)

    # ------------------------------------------------------------------ ovládanie

    def eligibility(self) -> dict:
        fams, excluded = self.hub.arb_books()
        ok = len(fams) >= 2
        reason = None if ok else (
            "žiadna stávkovka so známou rodinou nemá dostupný zdroj" if not fams else
            f"použiteľná je len rodina {next(iter(fams))} – arbitráž potrebuje aspoň dve nezávislé stávkovky")
        if not ok and excluded:
            reason += "; bez overenej rodiny (vyradené): " + ", ".join(e["bookmaker"] for e in excluded)
        return {"ok": ok, "families": fams, "excluded": excluded, "reason": reason}

    def start(self, min_profit: float | None = None, stake: float | None = None, *,
              execution: dict | None = None) -> tuple[bool, str]:
        # Retiring-worker gate pred každou mutáciou: stop/gate/fatal nastavujú
        # flag pod _lock pred cleanupom, _loop.finally ho púšťa s _thread=None.
        # Prvý precheck je bez _lock (callback môže _lock držať cez blokujúci
        # zapisovateľ): retiring flag sa číta atomicky pred akýmkoľvek čakaním.
        if getattr(self, "_worker_stopping", False):
            return False, "arb worker sa ešte zastavuje — štart odmietnutý, kým nedobehne"
        if self._archive_ram_blocked():
            return False, "archív len v RAM (dvojitá porucha) — štart odmietnutý, kým sa RAM nedrainuje/perzistuje"
        el = self.eligibility()
        if not el["ok"]:
            return False, el["reason"]
        if getattr(self, "_worker_stopping", False):
            return False, "arb worker sa ešte zastavuje — štart odmietnutý, kým nedobehne"
        # Recheck pod _lock po _begin_run nižšie môže ešte odmietnuť; tu len skorý
        # lacný reject bez vedľajších efektov (params/revalidator/run).
        with self._lock:
            if self._worker_stopping:
                return False, "arb worker sa ešte zastavuje — štart odmietnutý, kým nedobehne"
            if self._archive_ram_blocked():
                return False, "archív len v RAM (dvojitá porucha) — štart odmietnutý, kým sa RAM nedrainuje/perzistuje"
            try:
                stake = total_stake(stake, execution=execution)
            except (ValueError, OSError):
                return False, "Spoločný vklad sa nepodarilo načítať alebo uložiť."
            self.params = {"min_profit": min_profit, "stake": stake}
            if self.revalidator is not None:      # #8: revalidation musí poznať lovný prah a stake
                # PREMATCH prah revalidátora vždy = efektívny prah tejto jazdy:
                # explicitný (vrátane 0.0) alebo config.MIN_PROFIT pri None — nikdy
                # pozostatok z predchádzajúcej explicitnej jazdy. LIVE má vlastný
                # fallback v _input/_preliminary_allocation, revalidátor je PREMATCH.
                self.revalidator.min_profit_pct = float(min_profit) if min_profit is not None else float(config.MIN_PROFIT)
                self.revalidator._total_stake = stake
            now = self._clock()
            self._end_run(now)           # nové parametre výpočtu = nový beh štatistík
            ops_stop = getattr(self, "_ops_sync_stop", None)
            if ops_stop is not None:
                ops_stop.clear()
            self.running, self.started_at, self.stopped_at, self.error = True, now, None, None
            self._begin_run(self.profiles.snapshot(), now)
            if self._archive_ram_blocked():
                # Beh bol legitímne prijatý (_begin_run už mohol prvý záznam
                # odovzdať do fronty): pravdivo ho uzavri ako stopped cez
                # _end_run (FIFO queue), bez nového workera a bez rollbacku.
                self.running, self.stopped_at = False, now
                self.error = "archív len v RAM (dvojitá porucha) — štart odmietnutý po rechecku"
                self._end_run(now)
                log.error("štart odmietnutý po _begin_run: archív len v RAM")
                return False, self.error
            # Journal drain BEFORE worker spawn: a tick must not prune/revalidate
            # episodes whose operator terminal intent is still pending.
            needs_thread = self._thread is None or not self._thread.is_alive()
        if needs_thread:
            try:
                self._im_drain_pending()
            except Exception:
                log.warning("drain incorrect-match journal pri štarte zlyhal", exc_info=True)
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._worker_stopping = False
                if getattr(self, "_worker_owner", None) is None:
                    self._set_worker_owner(None)
                if getattr(self, "_thread", None) is None or not self._thread.is_alive():
                    owner = threading.Thread(target=self._loop, daemon=True, name="inspector-arb")
                    self._set_worker_owner(owner)
                    self._thread = owner
                    owner.start()
        self._wake.set()
        return True, "spustené"

    def stop(self, join_timeout: float | None = 5.0) -> bool:
        """Zastaví beh a spojí worker vlákno. Fail-closed: ak vlákno do timeoutu neskončí,
        vráti False a volateli nesmie zavrieť DB/históriu pred zastavením workera (Main).
        Revalidator pool sa tu NEzatvára (žije s procesom, zatvára ho `__main__`).
        ArchiveWriter sa tu NEzatvára ani nereplayuje — retry vlastní proces/bootstrap."""
        thread = None
        try:
            with self._lock:
                thread = self._thread
                if thread is not None and thread.is_alive():
                    self._claim_worker_retiring_locked()
                if self.running:
                    self.running, self.stopped_at = False, self._clock()
                    self._end_run(self.stopped_at)
        except Exception as e:  # noqa: BLE001 - priama história bez writera: úprimne viditeľné, nie swallow
            with self._lock:
                if self._thread is thread:
                    self.error = f"{type(e).__name__}: {e}"
            log.error("finalizácia behu pri zastavení zlyhala: %s: %s", type(e).__name__, e, exc_info=True)
            return False
        finally:
            # A late Hub callback must see running=False before the wake worker exits.
            self._cancel_hub_wake()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            with self._lock:
                claimed = self._thread is thread
            if claimed:
                self._wake.set()
            thread.join(timeout=join_timeout)
            if thread.is_alive():
                with self._lock:
                    if self._thread is thread:
                        log.error("arb worker sa nezastavil do %ss — fail-closed, DB sa nezatvára", join_timeout)
                return False
        self._stop_ops_review_sync(timeout=join_timeout)
        return True

    def _trigger_ops_review_sync(self, now: float) -> None:
        """Spustí synchronizáciu review dôkazov z `ops` na pozadí (single-flight, bez blokovania ArbSearch).
        Ak práve beží predchádzajúci beh, zlučuje požiadavku a spustí ešte jeden prechod po dokončení."""
        lock = getattr(self, "_ops_sync_lock", None)
        if lock is None:
            lock = self._ops_sync_lock = threading.Lock()
            self._ops_sync_thread = None
            self._ops_sync_running = False
            self._ops_sync_pending_now = None
            self._ops_sync_stop = threading.Event()
        with lock:
            if self._ops_sync_stop.is_set():
                return
            self._ops_sync_pending_now = now
            if self._ops_sync_running:
                return
            self._ops_sync_running = True
            t = threading.Thread(target=self._run_ops_review_sync, daemon=True, name="inspector-ops-review-sync")
            self._ops_sync_thread = t
            t.start()

    def _run_ops_review_sync(self) -> None:
        while True:
            with self._ops_sync_lock:
                if self._ops_sync_stop.is_set() or self._ops_sync_pending_now is None:
                    self._ops_sync_running = False
                    self._ops_sync_thread = None
                    return
                sync_now = self._ops_sync_pending_now
                self._ops_sync_pending_now = None
            try:
                from ..review_queue import sync_ops_review_evidence
                ops_snap = self.hub.ops_view()
                if not self._ops_sync_stop.is_set():
                    sync_ops_review_evidence(ops_snap, self.review_queue, now=sync_now)
            except Exception:
                log.debug("synchronizácia review_evidence z ops zlyhala", exc_info=True)

    def wait_ops_review_sync(self, timeout: float | None = 5.0) -> bool:
        """Počká na dobehnutie aktuálneho background `ops` review sync vlákna (pre testy/diagnostiku)."""
        lock = getattr(self, "_ops_sync_lock", None)
        if lock is None:
            return True
        with lock:
            t = getattr(self, "_ops_sync_thread", None)
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=timeout)
            return not t.is_alive()
        return True

    def _stop_ops_review_sync(self, timeout: float | None = 5.0) -> None:
        ops_stop = getattr(self, "_ops_sync_stop", None)
        if ops_stop is not None:
            ops_stop.set()
        lock = getattr(self, "_ops_sync_lock", None)
        if lock is None:
            return
        with lock:
            self._ops_sync_pending_now = None
            t = getattr(self, "_ops_sync_thread", None)
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=timeout)

    def _archive_gate_stop(self) -> None:
        """Dvojitá porucha (writer len RAM): pauza fail-closed na ďalšom ticku.
        Epizódy sa NEZATVÁRAJÚ (žiadne fabulované konce trhov): zostávajú
        active podľa normálneho TTL/identity, UI ich vidí ako non-actionable
        cez running=False. Už prijaté inflight callbacky na ne stále dosiahnu
        fence (state==active) a dokončia zápis v poradí pod _lock.
        Finálny save_run behu enqueue vždy (FIFO za inflight zápismi)."""
        now = self._clock()
        with self._lock:
            self._claim_worker_retiring_locked()
            self.error = "archív len v RAM (dvojitá porucha) — worker zastavený fail-closed"
            self._wake.set()
        log.error("archív v RAM-only stave (ram_pending>0): pauza worker; epizódy ostávajú active, nové admissions pozastavené")
        try:
            with self._stats_lock:
                self.compare.failed("A", self.error)
        except Exception:  # noqa: BLE001
            log.debug("compare.failed pri RAM gate zlyhal", exc_info=True)
        try:
            with self._lock:
                self._end_run(now)
        except Exception as e:  # noqa: BLE001 - save_run ide do writera; chyba nesmie maskovať gate
            log.error("final save_run pri RAM gate zlyhal: %s: %s", type(e).__name__, e, exc_info=True)
        with self._lock:
            self.running = False
            self.stopped_at = now

    def _worker_fatal(self, e: BaseException) -> None:
        """Nečakaná chyba workera: worker sa zastaví (running=False + error),
        lanes sa uzavru CENZUROVANE (nie ako obyčajný koniec trhu)."""
        log.exception("fatálna chyba arb workera — zastavujem")
        with self._lock:
            self._claim_worker_retiring_locked()
            self.error = f"{type(e).__name__}: {e}"
            self._wake.set()
        now = self._clock()
        try:
            with self._lock:
                changes = [(k, o) for k, ln in self.lanes.items()
                           for o in ln.close_all(now, "fatálna chyba workera", censored=True)]
                self._finish(changes, None)
        except Exception as cleanup_e:  # noqa: BLE001 - cleanup nesmie maskovať pôvodnú chybu
            log.error("cleanup po fatálnej chybe zlyhal: %s: %s", type(cleanup_e).__name__, cleanup_e, exc_info=True)
        try:
            with self._stats_lock:
                self.compare.failed("A", self.error)
        finally:
            with self._lock:
                self.running = False
                self.stopped_at = now

    def _hub_wake_guard(self):
        cond = getattr(self, "_hub_wake_cond", None)
        if cond is None:
            self._hub_wake_lock = threading.Lock()
            cond = self._hub_wake_cond = threading.Condition(self._hub_wake_lock)
            self._hub_wake_deadline = None
            self._hub_wake_thread = None
            self._hub_wake_stop = threading.Event()
            self._hub_wake_name = f"inspector-arb-hub-wake-{id(self):x}"
            self._hub_monotonic = time.monotonic
            self._hub_computing = False
        return cond

    def _on_hub_change(self) -> None:
        """Move one monotonic deadline; never create a thread per Hub change."""
        with self._hub_wake_guard():
            cond = self._hub_wake_cond
            if not getattr(self, "running", False) or getattr(self, "_hub_computing", False):
                return
            thread = getattr(self, "_hub_wake_thread", None)
            if thread is not None and thread.is_alive() and self._hub_wake_stop.is_set():
                return
            self._hub_wake_deadline = self._hub_monotonic() + HUB_WAKE_DEBOUNCE_SEC
            if thread is None or not thread.is_alive():
                self._hub_wake_stop.clear()
                thread = threading.Thread(target=self._hub_wake_worker, daemon=True, name=self._hub_wake_name)
                self._hub_wake_thread = thread
                thread.start()
            cond.notify_all()

    def _hub_wake_worker(self) -> None:
        try:
            while True:
                fire = False
                with self._hub_wake_guard():
                    cond = self._hub_wake_cond
                    if self._hub_wake_stop.is_set():
                        return
                    deadline = self._hub_wake_deadline
                    if deadline is None:
                        cond.wait()
                        continue
                    remaining = deadline - self._hub_monotonic()
                    if remaining > 0:
                        cond.wait(remaining)
                        continue
                    self._hub_wake_deadline = None
                    fire = bool(getattr(self, "running", False) and not self._hub_computing)
                    cond.notify_all()
                if fire:
                    self._wake.set()
        finally:
            with self._hub_wake_guard():
                cond = self._hub_wake_cond
                if self._hub_wake_thread is threading.current_thread():
                    self._hub_wake_thread = None
                cond.notify_all()

    def _cancel_hub_wake(self) -> None:
        with self._hub_wake_guard():
            cond = self._hub_wake_cond
            self._hub_wake_deadline = None
            self._hub_wake_stop.set()
            thread = getattr(self, "_hub_wake_thread", None)
            cond.notify_all()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        with self._hub_wake_guard():
            if self._hub_wake_thread is thread and (thread is None or not thread.is_alive()):
                self._hub_wake_thread = None

    def _wait_for_next_scan(self, spent: float) -> None:
        delay = max(0.0, float(self.interval) - float(spent))
        if delay <= 0.0:
            delay = min(HUB_WAKE_DEBOUNCE_SEC, max(0.001, float(self.interval)))
        # A wake raised during compute is deliberately consumed by this tick;
        # it must not turn the remaining interval into a zero-delay spin.
        with self._lock:
            if getattr(self, "running", False):
                self._wake.clear()
        self._wake.wait(delay)
        self._wake.clear()

    def _loop(self) -> None:
        try:
            while True:
                with self._lock:
                    if not self.running:
                        return
                if self._archive_ram_blocked():
                    self._archive_gate_stop()
                    return
                spent = 0.0
                with self._hub_wake_guard():
                    self._hub_computing = True
                try:
                    spent = self.run_once()
                except Exception as e:  # noqa: BLE001 – chyba výpočtu nesmie zhodiť inšpektor; je vidno v UI
                    log.exception("arbitráž inšpektora zlyhala")
                    now = self._clock()
                    with self._lock:
                        # Recoverable tick error: loop CONTINUES (next tick) —
                        # worker is not retiring, so no stopping claim here.
                        self.error = f"{type(e).__name__}: {e}"
                        changes = [(k, o) for k, ln in self.lanes.items()
                                   for o in ln.close_all(now, "chyba výpočtu", censored=True)]
                        self._finish(changes, None)
                    with self._stats_lock:
                        self.compare.failed("A", self.error)
                finally:
                    with self._hub_wake_guard():
                        self._hub_computing = False
                if self._archive_ram_blocked():
                    self._archive_gate_stop()
                    return
                self._save_run(self._clock())
                maybe_gc = getattr(self.hub, "maybe_full_gc", None)
                if maybe_gc is not None:
                    maybe_gc()
                self._wait_for_next_scan(spent)
        except Exception as e:  # noqa: BLE001 - nečakaná chyba (vrátane priameho zapisu bez writera)
            self._worker_fatal(e)
        finally:
            with self._lock:
                current = threading.current_thread()
                if self._thread is current:
                    self._thread = None
                    self._worker_owner = None
                    self._worker_stopping = False
                elif getattr(self, "_worker_owner", None) is current:
                    self._worker_owner = None
                    self._worker_stopping = False

    # ------------------------------------------------------------------ výpočet

    def _input(self, mark=None) -> Input:
        now = self._clock()
        evidence = evidence_snapshot(now=now)                 # I/O registra: nikdy pod zámkom
        if mark:
            mark("registry")
        self._seq += 1
        phases, events, witnesses, witness_streams = {}, {}, {}, ()
        with self.hub.snapshot(now) as snapshot:              # jeden lokálny okamih pre celý výpočet
            if mark:
                mark("snapshot")
            el = self.eligibility()
            family = {bk: fam for fam, members in el["families"].items() for bk in members}   # raz za cyklus
            if el["ok"]:
                if evidence.available:
                    witnesses = confidence.witness_snapshot(snapshot, family)
                    witness_streams = confidence.witness_stream_signature(snapshot, family)
                for live in (False, True):
                    sports = frozenset(config.LIVE_SPORTS) if live and config.LIVE_SPORTS else None
                    exports, families = [], set()
                    for bk in family:
                        evs, _report = self.hub.export(bk, live, now, sports)
                        events[f"{bk}/{'live' if live else 'prematch'}"] = len(evs)
                        if evs:
                            exports.append(evs)
                            families.add(family[bk])
                    if len(families) < 2:
                        continue
                    min_p = self.params.get("min_profit")
                    if min_p is None:
                        min_p = config.LIVE_MIN_PROFIT if live else config.MIN_PROFIT
                    max_age = (config.LIVE_MAX_AGE_SEC if live else config.MAX_ODDS_AGE_MIN * 60) or None
                    options = dict(total_stake=config.TOTAL_STAKE if live else self.params["stake"], min_profit=min_p,
                                   max_profit=config.LIVE_MAX_PROFIT if live else config.MAX_PROFIT,
                                   max_age_sec=max_age, round_to=config.STAKE_ROUND, family=family.__getitem__,
                                   now=now)
                    phases[live] = Phase(live, exports, options, max_age)
            versions = {bk: self.hub.version(bk) for bk in sorted(family)}
        observed = {live: confidence.stamp(witnesses.get(live, ()), prune_live=bool(live)) for live in phases}
        for live in (False, True):
            if live not in phases and not witnesses.get(live):
                confidence.prune_row_caches(live)
        revision = {"seq": self._seq, "at": now, "registry": evidence.revision, "books": versions}
        revision["digest"] = hashlib.sha256(json.dumps(revision, sort_keys=True, default=str).encode()).hexdigest()[:12]
        return Input(self._seq, now, evidence, el, family, phases, events, witnesses, observed, revision,
                     witness_streams=witness_streams)

    def _check(self, inp: Input) -> Check:
        checked_at = self._clock()
        final = evidence_snapshot(now=checked_at)             # I/O registra: pred zámkom aj pred kontrolami
        with self.hub.snapshot(checked_at) as snapshot:
            pass                                               # snímka sa ponechá pre obe dráhy
        return Check(checked_at, final, snapshot, inp.evidence.revision == final.revision, inp.family,
                     base_inp=inp)

    def _route_tipsport_review(self, comp: Computation, inp: Input) -> None:
        if self.review_queue is None or inp.now < self._next_identity_review:
            return
        plan, phase = comp.plans.get(False), inp.phases.get(False)
        if not plan or not (plan.groups or plan.alternatives) or phase is None:
            return
        self._next_identity_review = inp.now + 60
        native = {ev.id: ev for events in phase.exports for ev in events}
        cases = list(_review_cases(plan, native))
        if not cases:
            return
        try:
            known = self.review_queue.existing_keys([c[0] for c in cases])
            batch = []
            for i, proposal in enumerate(_review_proposals(cases, native, known), 1):
                batch.append(proposal)
                known.add(proposal["dedup_key"])
                if i == 8:
                    break
            if batch:
                if hasattr(self.review_queue, "submit_many"):
                    self.review_queue.submit_many(batch, now=inp.now)
                else:
                    for proposal in batch:
                        self.review_queue.submit(now=inp.now, **proposal)
        except Exception:
            log.warning("Návrhy identity: zápis odložený do ďalšej minúty", exc_info=True)

    def _owns_input_locked(self, lane: Lane, run_id: str | None) -> bool:
        return self.lanes.get(lane.key) is lane and (run_id is None or self._current_run_id_locked() == run_id)

    def _lane_run(self, lane: Lane, inp: Input, check: Check | None, run_id: str | None, mark=None) -> tuple:
        started, cpu, rss = time.perf_counter(), time.thread_time(), current_rss_mb()
        comp = lane.compute(inp)
        if mark:
            mark("compute")
        if check is None:
            check = self._check(inp)
        if mark:
            mark("native_snapshot")
        info = {"seq": inp.seq, "digest": inp.revision["digest"], "at": inp.now, "checked_at": check.at}
        with self._lock:
            if mark:
                mark("lock")
            # Vstup rozpracovaný cez zmenu profilu alebo behu nepatrí ani jednému z nich.
            # Vymenená dráha je už uzavretá, apply by v nej otvoril výskyty bez konca.
            stale = not self._owns_input_locked(lane, run_id)
            pending, rows = [], []
            if not stale:
                with self.hub.snapshot(reuse=check.snapshot):
                    changes = lane.apply(comp, inp, check)
                active = len(lane._active)
                pending = list(getattr(lane, "_pending_triggers", []) or [])
                rows = self._finish([(lane.key, o) for o in changes], info, write=False)
            lane._pending_triggers = []
        if mark:
            mark("apply")
        rss_after = current_rss_mb()
        metrics = {"seconds": time.perf_counter() - started, "cpu": time.thread_time() - cpu,
                   "done_at": self._clock(), "rss": rss_after,
                   "rss_delta": round(rss_after - rss, 1) if rss_after is not None and rss is not None else None}
        if stale:
            return check, None, metrics
        if rows:
            self._archive_write(rows)
        notified = lane.key == "A" and self._notify_pilot_dispatcher(before_revalidation=True)
        # Až po prvom commite histórie spusti revalidácie (#3 ordering).
        if lane.key == "A" and self.revalidator is not None:
            # Auto and manual share the publication record. Never opt it into pilot refresh.
            for entry in pending:
                try:
                    # atomický fence+admission: _lock držíme cez trigger() — ten len
                    # rezervuje záznam a submitne do poolu (žiadna synchrónna sieť),
                    # callback hook beží mimo revalidator zámku. Poradie zámkov
                    # search._lock -> revalidator._lock je už etablované (prune v apply).
                    # Žiadny bypass: staré 3-tuple záznamy sa odmietnu.
                    if len(entry) == 5:                    # legacy bez run: aktuálny beh
                        opp_row, ci, t_now, orig_row, fp = entry
                        _run_id = self.compare.run["id"] if self.compare.run else "-"
                    elif len(entry) == 6:
                        opp_row, ci, t_now, orig_row, fp, _run_id = entry
                    else:
                        continue
                    with self._lock:
                        if self._archive_ram_blocked():
                            break
                        cur = lane.opps.get(opp_row.get("key"))
                        if cur is None or cur is not orig_row or cur.get("state") != "active":
                            continue
                        if lane._active.get(opp_row.get("key")) is not ci:
                            continue
                        if _opp_fingerprint(cur) != fp:
                            continue
                        if not hasattr(self, "_reval_runs"):
                            self._reval_runs = {}
                        self._reval_runs[opp_row.get("key")] = _run_id
                        self.revalidator.trigger(opp_row, ci[0], now=max(t_now, self._clock()),
                                                 run_id=_run_id,
                                                 worker_id=int(getattr(self, "_worker_id", 0) or 0))
                except Exception as exc:
                    log.warning("Odložená revalidácia zlyhala: %s", type(exc).__name__)
        summary = summarize(lane.key, inp.seq, lane.params, comp, lightweight=("B" not in self.lanes))
        with self._stats_lock:
            self.compare.processed(lane.key, inp, summary, metrics, active, comp.counts, run_id)
        if lane.key == "A":
            if not notified:
                self._notify_pilot_dispatcher()
            self._route_tipsport_review(comp, inp)
        return check, summary, metrics

    def run_once(self) -> float:
        """Jeden vstup: A vždy, potom B (ak je zapnuté a stráž dovolí). Vráti čas strávený tieňom."""
        # I/O údržby nesmie spotrebovať platnosť ešte nespracovanej snímky.
        last = time.perf_counter(), time.thread_time()
        phases = {}

        def mark(name):
            nonlocal last
            end = time.perf_counter(), time.thread_time()
            phases[name] = tuple(round((b - a) * 1000, 1) for a, b in zip(last, end))
            last = end

        # Tick driver for journal partials: a row that became completable while
        # running (review/archive recovered) drains here, not only at start.
        try:
            self._im_drain_pending()
        except Exception:
            log.debug("tick drain incorrect-match journal zlyhal", exc_info=True)
        mark("journal")
        now = self._clock()
        if self.review_queue is not None and (now - self._last_ops_review_sync) >= 60.0:
            self._last_ops_review_sync = now
            self._trigger_ops_review_sync(now)
        mark("ops")
        inp = self._input(mark)
        mark("export")
        if self.compare.run is None:           # run_once bez start() (testy, offline replay) má tiež štatistiky
            self._begin_run(self.profiles.snapshot(), inp.now)
        run_id = self.compare.run["id"]        # vstup rozpracovaný cez hranicu behu sa nezapočíta
        check, summary_a, metrics_a = self._lane_run(self.lanes["A"], inp, None, run_id, mark)
        mark("commit_and_review")
        if inp.seq <= 12 or check.at - inp.now >= 5 or phases["journal"][0] + phases["ops"][0] >= 1000:
            _timing.info("Arb seq=%d check_ms=%.1f wall/cpu_ms=%s", inp.seq, (check.at - inp.now) * 1000, phases)
        lane_b = self.lanes.get("B")
        if lane_b is None or summary_a is None:
            return 0.0
        now = self._clock()
        run = self.compare.run
        ok, why, kind = self.guard.decide(now, metrics_a["done_at"] - inp.now,
                                          self.profiles.state["compare"]["max_cpu_share"],
                                          run["started"] if run else now)
        if not ok:
            rows = []
            with self._lock:
                with self._stats_lock:
                    self.compare.gap(inp.seq, why, kind, now, run_id)
                if kind == "pause" and self._owns_input_locked(lane_b, run_id):
                    changes = lane_b.close_all(now, f"tieň pozastavený: {why}", censored=True)
                    rows = self._finish([("B", o) for o in changes], None, write=False)
            if rows:
                self._archive_write(rows)
            return 0.0
        try:
            _check, summary_b, metrics_b = self._lane_run(lane_b, inp, check, run_id)
        except Exception as e:  # noqa: BLE001 – chyba tieňa nesmie ovplyvniť produkčnú dráhu
            log.exception("tieňová dráha B zlyhala")
            lane_b.error = f"{type(e).__name__}: {e}"
            now, rows = self._clock(), []
            with self._lock:
                if self._owns_input_locked(lane_b, run_id):
                    with self._stats_lock:
                        self.compare.failed("B", lane_b.error)
                        self.compare.gap(inp.seq, f"chyba výpočtu tieňa: {lane_b.error}", "error", now, run_id)
                    changes = lane_b.close_all(now, "chyba výpočtu tieňa", censored=True)
                    rows = self._finish([("B", o) for o in changes], None, write=False)
            if rows:
                self._archive_write(rows)
            return 0.0
        self.guard.note_run(metrics_b["done_at"], metrics_b["cpu"])
        if summary_b is not None:
            with self._stats_lock:
                self.compare.common(inp, summary_a, summary_b, run_id)
        return metrics_b["seconds"]

    @staticmethod
    def _diagnostic_opps(exports, resolved, plan, options, registry_revision):
        native = {event.id: event for events in exports for event in events}
        proven = {mid: frozenset(ev.members) for ev in resolved.confirmed if ev.identity_proof for mid in ev.members}
        pairs_by_event = {}
        groups = []
        for members, pairs in plan.groups:
            if sum(bool(native[mid].markets) for mid in members) < 2:
                continue
            ev = confidence.merge(members, pairs, native)
            ev.registry_revision = registry_revision
            groups.append(ProvisionalGroup(ev, ["identity_unverified"], list(members)))
            pairs_by_event[ev.id] = pairs
        if not groups:
            return
        for sb in classify_opportunities([], groups, **options).provisional:
            if not all(leg.quote is not None and leg.quote.ref for leg in sb.legs):
                continue
            selected = {f"{leg.bookmaker}:{leg.quote.ref}" for leg in sb.legs}
            if selected <= proven.get(min(selected), frozenset()):
                continue                        # overiteľný podsúbor patrí len overenej ceste
            rating = confidence.for_legs(pairs_by_event[sb.event.id], selected)
            if rating is not None:
                score, pairs = rating
                # _active potrebuje pôvodné objekty členov, nie kurzy všetkých zápasov fázy.
                members = {mid: native[mid] for mid in sb.event.members}
                yield sb, {"score": score, "pairs": [asdict(p) for p in pairs]}, members

    @staticmethod
    def _verified_confidence(sb):
        proof = sb.event.identity_proof
        selected = sorted({f"{leg.bookmaker}:{leg.quote.ref}" for leg in sb.legs})
        support = ["Presný výkop a overené poradie oboch účastníkov", "Overená jedinečnosť inštancie"]
        if any(kind == "competition" for kind, _ in proof.contexts):
            support.append("Overené identity oboch účastníkov a spoločnej súťaže")
        if any(kind != "competition" for kind, _ in proof.contexts):
            support.append("Spoločná overená externá referencia")
        return {"score": 100, "pairs": [asdict(confidence.Pair(
            a, b, 100, "same" if sb.event.orient[a] == sb.event.orient[b] else "swapped",
            100, 100, 0, tuple(support), ())) for a, b in combinations(selected, 2)]}

    def _block_reason(self, sb, evidence, now, max_age, family, *, spelling: bool = True):
        if any(self.hub.family(leg.bookmaker)["family"] != family.get(leg.bookmaker) for leg in sb.legs):
            return "family_changed"
        why = validate(sb, evidence, now, max_age, current=self.hub.current_fixture)
        if why is not None:
            return why
        if not current_cohort(sb.event, evidence, now, self.hub.identity_candidates, spelling=spelling):
            sb.identity_verified, sb.identity_valid_until = False, None
            return "cohort_conflict"
        return None

    def _record(self, sb, live: bool, max_age, now: float, family: dict[str, str], rating, diagnostic: bool) -> dict:
        legs = []
        proof = None if live else getattr(sb, "settlement_proof", None)
        is_verified = (not diagnostic) and bool(sb.identity_verified)
        for leg in sb.legs:
            fields = native_fields(leg)
            src, mid, sid, fid = (fields.get(k) for k in ("source", "market_id", "selection_id", "fixture"))
            current = self.hub.current_fixture(leg.bookmaker, src, fid, now, market_id=mid) if src else None
            fx = current[0] if current else None
            m = next((x for x in fx.markets if x.id == mid), None) if fx else None
            s = next((x for x in m.selections if x.id == sid), None) if m else None
            target = None
            if fx is not None and not live and leg.bookmaker in (
                    "FortunaSK", "NikeSK", "Tipos", "Synottip", "Stake", "TipsportSK"):
                # Kontrakt len pre túto natívnu nohu, nie plošné povolenie odkazov z katalógu.
                book = leg.bookmaker
                target = (_prematch_event_url(book, fx)
                          if fx.id == fid and m and m.status == OPEN and s and s.offered else None)
                dl = _prematch_link(book, fid, mid, sid, target if is_verified else None)
            elif fx is not None:
                dl = deeplink.resolve_deep_link(fx, leg.bookmaker, market=m, selection=s,
                                                verified=is_verified).as_dict()
            else:
                dl = {
                    "schema": deeplink.SCHEMA,
                    "bookmaker": leg.bookmaker,
                    "native_event_id": fid or "",
                    "native_market_id": mid,
                    "native_selection_id": sid,
                    "event_url": None,
                    "market_url": None,
                    "betslip_url": None,
                    "prefill_params": {},
                    "best_navigation_url": None,
                    "capabilities": None,
                    "limitations": ["fixture_unavailable"],
                }
            leg_obs_at = (
                getattr(s, "confirmed_at", None)
                or getattr(m, "confirmed_at", None)
                or leg.updated
            )
            legs.append({"outcome": leg.outcome, "bookmaker": leg.bookmaker, "family": family.get(leg.bookmaker),
                         "price": leg.price, "stake": leg.stake,
                         "link": dl["event_url"] if leg.bookmaker == "Tipos" and not live else leg.link,
                         "updated": leg.updated,
                         "observed_at": leg_obs_at,
                         "event_link": dl["event_url"] if leg.bookmaker == "Tipos" and not live else (fx.url if fx else None),
                         "deep_link": dl, "hud_event_url": target,
                         **fields,
                         "native_role": s.role if s else None,
                         "native_start": fx.start if fx else None, "native_competition": fx.competition if fx else None,
                         "event_name": fx.name if fx else None, "market_name": m.name if m else None,
                         "selection_name": s.name if s else None, "type_id": m.type_id if m else None,
                         # The native sport belongs to the event even when there is no settlement proof.
                         **({"sport": getattr(fx, "sport", None)} if not live else {}),
                         **({"rules_version": getattr(m, "rules_version", None)} if proof is not None else {}),
                         "semantics": _sem_dict(m.semantics) if m is not None and m.semantics else None})
            if (not live and leg.bookmaker == "TipsportSK" and sb.event.sport == "soccer"
                    and m and m.type_id == "ASIAN_TOTAL-1/1"):
                legs[-1]["tipsport_total_pair"] = m.extra.get("tipsport_total_pair") is True
        ev = sb.event
        sems = [l["semantics"] for l in legs if l["semantics"]]
        anom = consistency.evaluate_price_anomalies(sb, now=now)
        # 3-stavová kompatibilita vyhodnotenia: compatible | unknown | incompatible
        st_code, st_risks = settlement.settlement_status(
            sb.market, ev.sport, [l.get("family") or l["bookmaker"] for l in legs],
        )
        risk_text = "; ".join(settlement.RISKS.get(r, r) for r in st_risks)
        tiers = None if live else settlement_tiers(ev.sport, sb.market, legs)
        verdict = sb.settlement if live else completed_verdict(legs, tiers, sb.settlement, st_code)
        if verdict == "verified" or (live and st_code == settlement.VERIFIED):
            settlement_status = "compatible"
            # Natívny dôkaz riadneho dohrania nepokrýva predčasný koniec zápasu.
            warn_retirement = not live and "retirement" in st_risks
            settlement_warning = "Skreč a nenastúpenie: pravidlá neoverené" if warn_retirement else None
            settlement_warning_reason = risk_text if warn_retirement else None
        elif verdict == "incompatible" or st_code == settlement.INCOMPATIBLE:
            settlement_status = "incompatible"
            settlement_warning = "Confirmed incompatible settlement rules"
            settlement_warning_reason = risk_text or "nekompatibilné pravidlá vyhodnotenia"
        else:
            settlement_status = "unknown"
            settlement_warning = "Potentially incompatible settlement rules"
            settlement_warning_reason = risk_text or "kompatibilita vyhodnotenia medzi stávkovkami zatiaľ nie je overená"
        reval_state = {"status": "detected"}
        evidence = {}
        if tiers is not None:
            codes = settlement.publication_risks(verdict, tiers, st_risks)
            if proof is not None:
                # There is no approved producer today. Never synthesize a
                # version, exception, or empty list from the two legacy tiers.
                from ..execution import settlement_gate
                published = getattr(sb, "settlement_risk_codes", None)
                try:
                    proof = settlement_gate.SettlementProof.from_wire(proof).to_wire()
                except ValueError:
                    proof = None
                    codes.append("schema_invalid")
                if type(published) is list:
                    offered = settlement_gate.published_risks(published)
                    checked = settlement_gate.evaluate_settlement(proof)
                    if checked.allowed and not st_risks and not sb.risks and tiers == {
                            "completed": "verified", "postponement": "verified"} and verdict == "verified":
                        codes = []
                    codes = list(dict.fromkeys((*codes, *offered, *checked.risk_codes)))
            evidence = {"settlement_proof": proof, "settlement_risk_codes": codes}

        return {"key": sb.key, "live": live, "market": sb.market, "label": market_label(sb.market),
                "identity_verified": sb.identity_verified, "publication_verified": False,
                "settlement": verdict, "settlement_verified": verdict == settlement.VERIFIED, "klass": sb.klass,
                "settlement_tiers": tiers,
                **evidence,
                "settlement_status": settlement_status,
                "settlement_warning": settlement_warning,
                "settlement_warning_reason": settlement_warning_reason,
                "high_roi_review": bool(anom.requires_review),
                "revalidation": reval_state,
                "identity_provisional": diagnostic, "match_confidence": rating,
                "identity_valid_until": sb.identity_valid_until,
                "pending_recheck": anom.requires_recheck,
                "anomalies": anom.to_dict(),
                "profit": round(sb.profit_pct, 3), "best_profit": round(sb.profit_pct, 3), "stake": sb.total_stake,
                "event": {"id": ev.id, "sport": ev.sport, "league": ev.league, "home": ev.home, "away": ev.away,
                          "start": ev.native_start if ev.native_start is not None else ev.start.timestamp(),
                          "live": ev.live, "score": ev.score, "clock": ev.clock},
                "legs": legs, "max_age": max_age, "first_seen": now, "active_since": now, "last_seen": now,
                "detected_at": now,
                "verified_at": (now if (is_verified and verdict == "verified") else None),
                "confirmed_at": None,
                "state": "active", "reason": None, "invalid_at": None, "changes": 0,
                # rovnaký kľúč scannera = rovnaký význam podľa semantics.engine_market; nohy krížových trhov
                # (1X2 vs. dvojitá šanca) majú zámerne rôzne rodiny, preto sa porovnáva obdobie a rozsah
                "equivalence": {"engine_key": sb.market,
                                "period_scope": sorted({f"{x['period']}/{x['scope']}" for x in sems}),
                                "verified": len(sems) == len(legs)}}

    def revalidate_opportunity(self, opp_key: str, *, force: bool = True) -> dict:
        """Manuálna/API revalidácia. LIVE príležitosť nikdy neprejde refresh cestou
        (gateway live nedokáže — baseline #5): vráti aktuálny stav bez invalidácie.

        PREMATCH admission je JEDNORAZOVÁ a pred dispatchom: pod Arb→writer
        zachytí immutable (worker_id, run_id), uvoľní zámky a až potom volá
        sync revalidation (žiadna sieť pod zámkami). Revalidátor nesie stamp
        na zázname, callback ho číta z emisie. Ak outage začne až po admission,
        výsledok sa zachová (outbox replay), neskoré odmietnutie neexistuje."""
        lane = None
        opp = None
        sb = None
        is_live = False
        stamp_run: str | None = None
        stamp_worker: int | None = None
        with self._lock:
            for ln in self.lanes.values():
                if opp_key in ln.opps:
                    lane = ln
                    opp = dict(ln.opps[opp_key], legs=[dict(l) for l in ln.opps[opp_key]["legs"]])
                    active_tuple = ln._active.get(opp_key)
                    sb = active_tuple[0] if active_tuple is not None else None
                    break
            if opp is None:
                raise KeyError("opportunity_not_found")
            is_live = bool(opp.get("live"))
            if not is_live:
                # Admission + stamp atomicky PRED dispatchom (Arb → writer).
                try:
                    with self._admitted("manuálna revalidácia"):
                        stamp_worker = int(getattr(self, "_worker_id", 0) or 0)
                        stamp_run = self._current_run_id_locked()
                        if not hasattr(self, "_reval_runs"):
                            self._reval_runs = {}
                        self._reval_runs[opp_key] = stamp_run
                except ArchiveMutationBlocked:
                    return {"ok": False, "key": opp_key,
                            "error": "archív len v RAM — manuálna revalidácia odmietnutá"}
        if lane is None:
            raise KeyError("opportunity_not_found")
        # Bez zámkov: pomalá sieťová revalidácia nesie immutable stamp.
        res = self.revalidator.state_for(opp_key) if is_live else \
            self.revalidator.revalidate_sync(
                opp, sb, force=force, run_id=stamp_run, worker_id=stamp_worker)
        with self._lock:
            cur = lane.opps.get(opp_key)
            now = _now_from_clock(self)
            if cur is None:
                clean = {**res, "allocation": None, "confirmed_profit": None,
                         "guarantee_verified": False, "quotes_fresh": False,
                         "estimated_profit": None,
                         "observed_profit": res.get("confirmed_profit")
                         if res.get("confirmed_profit") is not None
                         else res.get("estimated_profit")}
                if not is_live:
                    clean["status"] = "invalidated"
                    if res.get("status") != "invalidated" or not clean.get("reason"):
                        clean["reason"] = "opportunity_invalid"
            else:
                cur = dict(cur, legs=[dict(l) for l in cur["legs"]])
                proved = lane._current_proof(
                    cur, res, res.get("allocation"), now=now,
                    live_deadline=lane._live_deadline(cur, now) if cur.get("live") else None)
                clean = lane._sanitize_reval(cur, res, running=bool(getattr(self, "running", True)),
                                             row_now=now, proved=proved)
                if not is_live:
                    provisional_ok = (cur.get("identity_provisional") is True
                                      and cur.get("klass") == "provisional"
                                      and cur.get("identity_valid_until") is None)
                    row_bad = (cur.get("state") != "active"
                               or cur.get("end_cause") == "operator_incorrect_match"
                               or (not cur.get("identity_verified") and not provisional_ok))
                    if row_bad or (clean.get("status") == "confirmed" and not proved):
                        obs = clean.get("observed_profit")
                        if obs is None:
                            obs = (res.get("confirmed_profit")
                                   if res.get("confirmed_profit") is not None
                                   else res.get("estimated_profit"))
                        reason = (cur.get("end_cause")
                                  or (clean.get("reason") if clean.get("status") == "invalidated" else None)
                                  or ("opportunity_invalid" if row_bad else "proof_not_current"))
                        clean = {**clean, "status": "invalidated", "reason": reason,
                                 "allocation": None, "confirmed_profit": None,
                                 "guarantee_verified": False, "quotes_fresh": False,
                                 "estimated_profit": None, "observed_profit": obs}
                if is_live and clean.get("status") == "estimated":
                    clean = {**clean, "estimated_profit": None, "quotes_fresh": False,
                             "allocation": None}
        out = {"ok": True, "key": opp_key, "revalidation": clean}
        if is_live:
            out["live"] = True
        return out

    # ---------------------------------------------------------- incorrect-match journal
    def _imj(self) -> IncorrectMatchJournal:
        j = getattr(self, "_incorrect_match_journal", None)
        if j is None:
            j = IncorrectMatchJournal(self._incorrect_match_journal_path)
            self._incorrect_match_journal = j
        return j

    def _imj_existing(self):
        """Existing journal only; None when the file was never created (no DB creation)."""
        j = getattr(self, "_incorrect_match_journal", None)
        if j is not None:
            return j
        return self._imj() if IncorrectMatchJournal.path_exists(self._incorrect_match_journal_path) else None

    def im_has_unarchived(self) -> bool:
        """Startup gate probe (archived=0 only): no Arb lock, no DB creation; unreadable = fail-closed True."""
        try:
            j = getattr(self, "_incorrect_match_journal", None)
            if j is not None:
                return bool(j.has_unarchived())
            return bool(IncorrectMatchJournal.has_unarchived_at_path(self._incorrect_match_journal_path))
        except Exception:
            return True

    # MarkerOrdering compatibility: probe keys on unarchived rows, never incomplete/review state.
    im_has_pending = im_has_unarchived

    def _imj_read(self, report_id: str | None = None, opp_key: str | None = None) -> dict | None:
        try:
            j = self._imj_existing()
            if j is None:
                return None
            return j.get(report_id) if report_id else j.latest_for_key(opp_key or "")
        except Exception as e:
            raise IncorrectMatchJournalError(
                f"incorrect-match journal čítanie zlyhalo pred efektom: {_err_str(e)}") from e

    def _imj_read_episode(self, opp_key: str, episode_since: float) -> dict | None:
        try:
            j = self._imj_existing()
            return None if j is None else j.get_for_episode(opp_key, float(episode_since))
        except Exception as e:
            raise IncorrectMatchJournalError(
                f"incorrect-match journal čítanie zlyhalo pred efektom: {_err_str(e)}") from e

    def _imj_read_attempt(self, attempt_id: str) -> dict | None:
        try:
            j = self._imj_existing()
            return None if j is None else j.get_by_attempt(attempt_id)
        except Exception as e:
            raise IncorrectMatchJournalError(
                f"incorrect-match journal čítanie zlyhalo pred efektom: {_err_str(e)}") from e

    def _im_finish_rows(self, row) -> bool:
        """Zápis terminálnych riadkov s ORIGINÁLNYM run/meta z journalu.
        True len pri overenej durable aplikácii: writer True ≠ dôkaz (history.write
        ovú True aj pri closed-target skip), preto sa terminál číta späť z histórie.
        Empty finish_rows = archived bez writera."""
        fr = row.get("finish_rows") or []
        if not fr:
            return True
        if self.history is None and getattr(self, "archive_writer", None) is None:
            return True
        out = []
        for lane_key, opp, run_id, meta in fr:
            out.append((lane_key, run_id, copy.deepcopy(opp), copy.deepcopy(meta)))
        sink = self._archive_sink()
        if sink is None:
            return True
        writer = getattr(self, "archive_writer", None)
        if writer is not None:
            if isinstance(writer, ArchiveWriter):
                applied = bool(writer.write(out, batch_id=row.get("archive_batch_id") or row.get("report_id"),
                                             before_recovery=True))
            else:
                applied = bool(writer.write(out, batch_id=row.get("archive_batch_id") or row.get("report_id")))
        else:
            applied = sink.write(out)
            if applied is False:
                raise OSError("disk_paused: priamy zápis histórie zamietnutý (False), nič sa neuložilo")
            applied = bool(applied)
        return bool(applied and self._archive_evidence_matches(row, out))

    def _archive_evidence_matches(self, row, out) -> bool:
        """Exact durable proof per finish row via ArbHistory.terminal_exists
        (producer/lane/run/key + exact or persisted-alias since + group/end).
        No UI search, no interval/active fallback; missing method = False."""
        hist = getattr(self, "history", None)
        check = getattr(hist, "terminal_exists", None) if hist is not None else None
        if not callable(check):
            return False
        try:
            from .arb_history import group_key as _gk
            for lane_key, run_id, opp, meta in out:
                since = opp.get("active_since") or opp.get("first_seen")
                if since is None or opp.get("key") is None:
                    return False
                if not check(lane=lane_key, run=run_id, key=opp["key"], since=float(since),
                             group_key=_gk(opp), end_kind="rejected",
                             end_cause="operator_incorrect_match"):
                    return False
            return True
        except Exception:
            return False

    def _im_result(self, row: dict, *, replayed: bool) -> dict:
        payload = row.get("payload") or {}
        override_done = bool(row.get("override_done"))
        archived = bool(row.get("archived"))
        review_done = bool(row.get("review_done"))
        review_error = row.get("review_error")
        review_pending = not review_done
        if review_pending and not review_error:
            review_error = "review_pending"
        complete = override_done and archived and review_done
        retryable = not complete and (not archived or bool(row.get("review_retryable", 1)) or not override_done)
        if not archived:
            retryable = True
        return {
            "ok": bool(complete),
            "status": "complete" if complete else "partial",
            "key": row.get("opp_key"),
            "report_id": row.get("report_id"),
            "pair_key": row.get("pair_key"),
            "episode_since": row.get("episode_since"),
            "fingerprint": row.get("fingerprint"),
            "override_recorded": override_done,
            "override_error": row.get("override_error"),
            "archived": archived,
            "archive_error": row.get("archive_error"),
            "review_id": row.get("review_id") if review_done else None,
            "review_done": review_done,
            "review_pending": review_pending,
            "review_error": None if review_done else review_error,
            "review_retryable": bool(row.get("review_retryable", 1)) if not review_done else False,
            "replayed": bool(replayed),
            "retryable": bool(retryable),
            "native_events": payload.get("native_events") or [],
        }

    def _im_apply_phase_a(self, row: dict) -> None:
        """Override + lane invalidation + archive (volať pod _lock+_admitted).
        compare.closed len pri live inactive prechode; žiadna sieť, žiadna queue IO."""
        rid = row["report_id"]
        if not row.get("override_done"):
            try:
                store = MatchStore(self.registry_path, panel=True)
                try:
                    store.add_override("pair", row["pair_key"], "different",
                                       author=row.get("author") or "operator", reason=row.get("note") or "")
                    active = store.active_overrides().get(("pair", row["pair_key"]))
                finally:
                    store.close()
                if not active or active.get("verdict") != "different":
                    raise RuntimeError("override_not_active_different")
                self._imj().update_phase(rid, override_done=True, override_error=None)
                row["override_done"] = 1
                row["override_error"] = None
            except Exception as e:
                err = _err_str(e)
                log.warning("zápis pair override pre %s zlyhal: %s", row["pair_key"], err, exc_info=True)
                try:
                    self._imj().update_phase(rid, override_error=err)
                except Exception:
                    pass
                row["override_done"] = 0
                row["override_error"] = err
        live_closed = []
        for item in (row.get("finish_rows") or []):
            lane_key, snap = item[0], item[1]
            lane = self.lanes.get(lane_key)
            if lane is None:
                continue
            cur = lane.opps.get(row["opp_key"])
            if cur is None or cur.get("state") != "active":
                continue
            if row.get("fingerprint") and _opp_fingerprint(cur) != row["fingerprint"]:
                continue
            ep_row = _num(row.get("episode_since"))
            ep_cur = _num(cur.get("active_since")) or _num(cur.get("first_seen"))
            if ep_row is not None and ep_cur is not None and ep_cur != ep_row:
                continue
            cur.update(state="invalid", invalid_at=snap.get("invalid_at") or row.get("reported_at"),
                       identity_verified=False, publication_verified=False,
                       last_seen=max(float(cur.get("last_seen") or 0.0), float(snap.get("last_seen") or row.get("reported_at") or 0.0)),
                       reason=snap.get("reason"), end_cause=snap.get("end_cause") or "operator_incorrect_match",
                       end_kind=snap.get("end_kind") or "rejected")
            lane._active.pop(row["opp_key"], None)
            if not cur.get("preliminary"):
                live_closed.append((lane_key, cur))
        for lane_key, cur in live_closed:
            with self._stats_lock:
                self.compare.closed(lane_key, cur)
        if not row.get("archived"):
            try:
                if not self._im_finish_rows(row):
                    err = "archive_outbox_pending"
                    try:
                        self._imj().update_phase(rid, archive_error=err)
                    except Exception:
                        pass
                    row["archived"] = 0
                    row["archive_error"] = err
                    return
                self._imj().update_phase(rid, archived=True, archive_error=None)
                row["archived"] = 1
                row["archive_error"] = None
            except Exception as e:
                err = _err_str(e)
                log.warning("archív incorrect-match %s zlyhal: %s", rid, err, exc_info=True)
                try:
                    self._imj().update_phase(rid, archive_error=err)
                except Exception:
                    pass
                row["archived"] = 0
                row["archive_error"] = err

    def _im_review_kwargs(self, row: dict) -> dict:
        payload = row.get("payload") or {}
        opp = payload.get("opportunity") or {}
        events = payload.get("native_events") or []
        rid = row["report_id"]
        return dict(category="identity", entity_type="event_match",
                    bookmaker="+".join(sorted({str(l.get("bookmaker") or "") for l in opp.get("legs") or []})),
                    source="inspector_incorrect_match",
                    sport=str((opp.get("event") or {}).get("sport") or ""),
                    competition=str((opp.get("event") or {}).get("league") or ""),
                    native_identifiers={"opportunity_key": row["opp_key"], "pair_key": row["pair_key"],
                                       "report_id": rid, "market": opp.get("market"), "events": events},
                    raw_labels={"event": f"{(opp.get('event') or {}).get('home', '')} vs {(opp.get('event') or {}).get('away', '')}".strip(),
                                "market": opp.get("label") or opp.get("market"),
                                "legs": [f"{e['bookmaker']}: {e['home']} vs {e['away']} ({e['competition']})" for e in events]},
                    reason=f"operator_incorrect_match: {row.get('note') or ''}",
                    existing_evidence={"match_confidence": opp.get("match_confidence"),
                                       "identity_verified": opp.get("identity_verified"),
                                       "settlement": opp.get("settlement"), "profit": opp.get("profit"),
                                       "override_recorded": bool(row.get("override_done")),
                                       "operator_reason": row.get("note") or ""},
                    fixture_example={"opportunity": opp, "native_events": events,
                                     "reported_at": row.get("reported_at"), "report_id": rid},
                    impact_score=95.0, dedup_key=f"incorrect_match_report|{rid}", now=row.get("reported_at"))

    def _im_record_review(self, row: dict, review_rec, review_exc) -> None:
        """Persist outcome of an unlocked review submit (short journal write only)."""
        rid = row["report_id"]
        review_id = review_rec.get("proposal_id") if isinstance(review_rec, dict) else None
        if review_exc is None and not review_id:
            review_exc = RuntimeError("review_queue_submit_no_proposal_id")
        if review_exc is None:
            try:
                self._imj().update_phase(rid, review_done=True, review_id=review_id,
                                         review_error=None, review_retryable=False, review_claimed=False)
                row["review_done"] = 1
                row["review_id"] = review_id
                row["review_error"] = None
                row["review_claimed"] = 0
                row["review_retryable"] = 0
                return
            except Exception as e:
                review_exc = e
        err = _err_str(review_exc)
        retryable = _im_retryable(review_exc)
        log.warning("zápis do Review Queue zlyhal (%s): %s", rid, err, exc_info=True)
        try:
            self._imj().update_phase(rid, review_error=err, review_retryable=retryable, review_claimed=False)
        except Exception:
            pass
        row["review_error"] = err
        row["review_retryable"] = 1 if retryable else 0
        row["review_claimed"] = 0

    def _im_drive(self, report_id: str, *, replayed: bool, background: bool = False) -> dict:
        """Replay/driver by report id. Phase A (override/lane/archive) runs atomically
        under _lock+admission (hierarchy Arb→writer); the review submit runs with NO
        Arb/writer lock held (queue IO may block on its DB), then only the journal
        receipt is persisted. Never raises for handled partial phases.
        Background ticks never wait for an in-flight manual submission."""
        cur = self._imj_read(report_id=report_id)
        if cur is None:
            raise KeyError("report_not_found")
        if not (cur.get("override_done") and cur.get("archived")):
            with self._lock, self._admitted("nahlásenie incorrect-match"):
                cur = self._imj_read(report_id=report_id) or cur
                if not (cur.get("override_done") and cur.get("archived")):
                    self._im_apply_phase_a(cur)
        if cur.get("review_done"):
            return self._im_result(cur, replayed=replayed)
        if not cur.get("archived"):
            return self._im_result(cur, replayed=replayed)
        if self.review_queue is None:
            err = "review_queue_unavailable"
            try:
                self._imj().update_phase(report_id, review_error=err, review_retryable=True)
            except Exception:
                pass
            cur["review_error"] = err
            cur["review_retryable"] = 1
            return self._im_result(cur, replayed=replayed)
        # Process-local in-flight fence, non-blocking per report id: the first
        # drive leads the submit; a duplicate replayed (tick/drain) drive
        # returns the truthful existing partial immediately — it must NEVER
        # wait behind an in-flight manual submit (check-then-drive race), and
        # no sqlite IO happens under the fence lock. A duplicate manual drive
        # waits on the leader's notify (no timed polling), then reads the
        # receipt outside the lock. The DB review_claimed marker is only an
        # advisory hint — a stale 1 left by a dead process NEVER blocks retry
        # (restart replay re-submits; ReviewQueue once=True returns the
        # original proposal without bumping observation_count or evidence).
        rlock = getattr(self, "_im_review_lock", None)
        if rlock is None:
            rlock = self._im_review_lock = threading.Condition(threading.Lock())
            self._im_review_inflight = set()
        leader = False
        with rlock:
            if report_id not in self._im_review_inflight:
                self._im_review_inflight.add(report_id)
                leader = True
            elif not background:
                while report_id in self._im_review_inflight:
                    rlock.wait()
        if not leader:
            if background:
                return self._im_result(cur, replayed=replayed)
            fresh = self._imj_read(report_id=report_id) or cur
            return self._im_result(fresh, replayed=replayed)
        try:
            if not cur.get("review_claimed"):
                try:
                    self._imj().update_phase(report_id, review_claimed=True)
                    cur["review_claimed"] = 1
                except Exception:
                    pass
            kwargs = self._im_review_kwargs(cur)
            # once=True ONLY here: dedup_key is the per-report receipt; a retry
            # after a lost ACK (or a crash after the queue COMMIT) returns the
            # original row without bumping observation_count or evidence.
            try:
                review_rec = self.review_queue.submit(once=True, **kwargs)
                review_exc = None
            except Exception as e:
                review_rec = None
                review_exc = e
            self._im_record_review(cur, review_rec, review_exc)
            return self._im_result(cur, replayed=replayed)
        finally:
            with rlock:
                self._im_review_inflight.discard(report_id)
                rlock.notify_all()

    def _im_drain_cursor(self, name: str):
        cursors = getattr(self, "_im_drain_cursors", None)
        if cursors is None:
            cursors = self._im_drain_cursors = {}
        return cursors.get(name)

    def _im_set_drain_cursor(self, name: str, cur) -> None:
        cursors = getattr(self, "_im_drain_cursors", None)
        if cursors is None:
            cursors = self._im_drain_cursors = {}
        if cur is None:
            cursors.pop(name, None)
        else:
            cursors[name] = cur

    @staticmethod
    def _im_drain_next_page(list_fn, cur, limit):
        rows = list_fn(limit=limit, after=cur)
        if cur is not None and not rows:
            rows = list_fn(limit=limit)          # tail exhausted: deterministic wraparound
        if len(rows) < limit:
            nxt = None
        else:
            last = rows[-1]
            nxt = (last.get("created_at"), last.get("rowid"))
            if nxt[0] is None or nxt[1] is None:
                nxt = None
        return rows, nxt

    def _im_drain_pending(self) -> None:
        """Drive a bounded fair keyset page of incomplete journal rows each call.
        Serialized by a non-blocking drain lock (start/manual/replay-thread may
        call concurrently); never raises to the caller. A RAM-blocked or failing
        row stops only itself, and the per-stream (created_at,rowid) cursor moves
        past its page so later recoverable rows are reached deterministically."""
        lock = getattr(self, "_imj_drain_lock", None)
        if lock is None:
            lock = self._imj_drain_lock = threading.Lock()
        if not lock.acquire(blocking=False):
            return
        try:
            j = self._imj_existing()
            if j is None:
                return
            try:
                writer = getattr(self, "archive_writer", None)
                held = bool(getattr(writer, "recovery_held", False)) if writer is not None else False
                # Startup gate: unarchived intents first — a page of older
                # review-only rows must never starve the terminal holding recovery.
                if held:
                    urows, nxt_u = self._im_drain_next_page(
                        j.list_unarchived, self._im_drain_cursor("unarchived"), 50)
                    self._im_set_drain_cursor("unarchived", nxt_u)
                    seen = {r["report_id"] for r in urows}
                    irows, nxt_i = self._im_drain_next_page(
                        j.list_incomplete, self._im_drain_cursor("incomplete"), 50)
                    self._im_set_drain_cursor("incomplete", nxt_i)
                    rows = urows + [r for r in irows if r["report_id"] not in seen]
                else:
                    rows, nxt = self._im_drain_next_page(
                        j.list_incomplete, self._im_drain_cursor("incomplete"), 50)
                    self._im_set_drain_cursor("incomplete", nxt)
            except Exception:
                log.warning("drain incorrect-match journal: zoznam zlyhal", exc_info=True)
                return
            for row in rows:
                try:
                    # Skip only a review actually in flight in THIS process; a stale
                    # DB review_claimed from a dead process must never block retry.
                    inflight = getattr(self, "_im_review_inflight", None)
                    rlock = getattr(self, "_im_review_lock", None)
                    claimed_now = False
                    if inflight is not None and rlock is not None:
                        with rlock:
                            claimed_now = row["report_id"] in inflight
                    if claimed_now and row.get("archived") and not row.get("review_done"):
                        continue  # review in flight in another drive; tick must not re-enter
                    if not (row.get("override_done") and row.get("archived")):
                        try:
                            with self._lock, self._admitted("nahlásenie incorrect-match"):
                                cur = j.get(row["report_id"]) or row
                                if not (cur.get("override_done") and cur.get("archived")):
                                    self._im_apply_phase_a(cur)
                        except ArchiveMutationBlocked:
                            log.debug("drain incorrect-match %s: archív v RAM, preskakujem", row.get("report_id"))
                            continue
                    self._im_drive(row["report_id"], replayed=True, background=True)
                except Exception:
                    log.warning("drain incorrect-match journal %s zlyhal", row.get("report_id"), exc_info=True)
        finally:
            lock.release()

    def report_incorrect_match(self, opp_key: str, *, author: str = "operator", reason: str = "",
                              report_id: str | None = None, episode_since: float | None = None,
                              attempt_id: str | None = None) -> dict:
        """Operátorská akcia 'Incorrect match' priamo z príležitosti v Inspectore.

        Zachová presnú príležitosť aj natívne eventy, zapíše trvalé zamietnutie páru (`override`
        `scope='pair', verdict='different'`) bez narušenia nesúvisiacich mapovaní, zaradí prípad
        do Review Queue a okamžite zneplatní aktívnu príležitosť v Inspectore.
        Poradie: durable journal intent (pred banom) → override → _finish archivácia
        (pred queue) → review submit. Replay z journalu je nezávislý od lane.
        """
        now = self._clock()
        # Explicitné report_id: replay/drive presne toho reportu.
        if report_id:
            row0 = self._imj_read(report_id=report_id)
            if row0 is None:
                raise KeyError("report_not_found")
            if row0.get("opp_key") not in (None, opp_key):
                raise KeyError("report_not_found")
            if episode_since is not None and row0.get("episode_since") is not None \
                    and float(episode_since) != float(row0["episode_since"]):
                raise ValueError("episode_mismatch")
            return self._im_drive(report_id, replayed=True)
        if attempt_id:
            row_a = self._imj_read_attempt(attempt_id)
            if row_a is not None:
                if row_a.get("opp_key") not in (None, opp_key):
                    raise ValueError("episode_mismatch")
                if episode_since is not None and row_a.get("episode_since") is not None \
                        and float(episode_since) != float(row_a["episode_since"]):
                    raise ValueError("episode_mismatch")
                if report_id and row_a.get("report_id") != report_id:
                    raise ValueError("episode_mismatch")
                return self._im_drive(row_a["report_id"], replayed=True)
        # Episode-bound retry bez report_id: presný journal riadok epizódy.
        if episode_since is not None:
            row_e = self._imj_read_episode(opp_key, float(episode_since))
            if row_e is not None:
                return self._im_drive(row_e["report_id"], replayed=True)
        with self._lock:
            opp = None
            for lane in self.lanes.values():
                if opp_key in lane.opps:
                    opp = dict(lane.opps[opp_key], legs=[dict(l) for l in lane.opps[opp_key]["legs"]])
                    break
        if opp is None:
            if episode_since is not None:
                raise KeyError("opportunity_not_found")
            row0 = self._imj_read(opp_key=opp_key)
            if row0 is not None and not (row0.get("override_done") and row0.get("archived") and row0.get("review_done")):
                return self._im_drive(row0["report_id"], replayed=True)
            raise KeyError("opportunity_not_found")
        if episode_since is not None:
            _live_ep = _num(opp.get("active_since")) or _num(opp.get("first_seen"))
            if _live_ep is not None and float(episode_since) != float(_live_ep):
                raise ValueError("episode_mismatch")
        native_events = []
        event_ids: list[str] = []
        for leg in opp["legs"]:
            bk, src, fid, mid = leg.get("bookmaker"), leg.get("source"), leg.get("fixture"), leg.get("market_id")
            cur = self.hub.current_fixture(bk, src, fid, now, market_id=mid) if (bk and src and fid) else None
            fx = cur[0] if cur else None
            eid = f"{bk}:{fid}" if (bk and fid) else ""
            if eid:
                event_ids.append(eid)
            native_events.append({
                "bookmaker": bk, "source": src, "native_event_id": fid, "event_id": eid,
                "home": fx.home if fx else opp["event"].get("home"),
                "away": fx.away if fx else opp["event"].get("away"),
                "competition": fx.competition if fx else opp["event"].get("league"),
                "sport": fx.sport if fx else opp["event"].get("sport"),
                "start_at": fx.start if fx else opp["event"].get("start"),
                "market_id": mid, "selection_id": leg.get("selection_id"),
                "market_name": leg.get("market_name"), "selection_name": leg.get("selection_name"),
                "price": leg.get("price"), "updated": leg.get("updated"),
                "refs": dict(fx.refs) if (fx and fx.refs) else {},
            })
        unique_eids = sorted(set(event_ids))
        if len(unique_eids) < 2:
            raise ValueError("insufficient_native_events")
        pair_key = "|".join(unique_eids)
        note = (reason or "").strip() or "operator_incorrect_match"
        ep_snap = _num(opp.get("active_since")) or _num(opp.get("first_seen"))
        fingerprint = _opp_fingerprint(opp)
        rid = "imr_" + hashlib.sha256(f"{opp_key}|{ep_snap}|{fingerprint}".encode()).hexdigest()[:20]
        author = author or "operator"
        # Snapshot finish riadkov vopred (pod _lock, pred lookupmi sa nezmení).
        def _inv(snap):
            snap.update(state="invalid", invalid_at=now, identity_verified=False, publication_verified=False,
                        last_seen=max(float(snap.get("last_seen") or 0.0), float(now)),
                        reason=f"operator_incorrect_match: {note}",
                        end_cause="operator_incorrect_match", end_kind="rejected")
            return snap
        with self._lock:
            finish_rows = []
            run_id = self.compare.run["id"] if self.compare.run else "-"
            for lkey, lane in self.lanes.items():
                r = lane.opps.get(opp_key)
                if r is not None and r.get("state") == "active":
                    meta = self._meta(lane, lane.last_input)
                    if meta.get("profile") is None:
                        meta["profile"] = {"name": None, "version": None, "digest": None}
                    finish_rows.append([lkey, _inv(copy.deepcopy(r)), run_id, copy.deepcopy(meta)])
            if not finish_rows:
                lane0 = self.lanes.get("A")
                meta0 = (self._meta(lane0, lane0.last_input) if lane0 is not None
                         else {"lane": "A", "profile": {"name": None, "version": None, "digest": None},
                               "config_revision": None, "input": {"seq": None, "digest": None}})
                if meta0.get("profile") is None:
                    meta0["profile"] = {"name": None, "version": None, "digest": None}
                finish_rows = [["A", _inv(copy.deepcopy(opp)), run_id, meta0]]
        payload = {"opportunity": opp, "native_events": native_events}
        new_row = {"report_id": rid, "opp_key": opp_key, "episode_since": ep_snap,
                   "fingerprint": fingerprint, "pair_key": pair_key, "author": author,
                   "note": note, "reported_at": now, "created_at": now, "updated_at": now,
                   "payload": payload, "finish_rows": finish_rows,
                   "archive_batch_id": "im-" + rid, "attempt_id": attempt_id}
        with self._lock, self._admitted("nahlásenie incorrect-match"):
            cur_opp = None
            for lane in self.lanes.values():
                if opp_key in lane.opps:
                    cur_opp = lane.opps[opp_key]
                    break
            _ep_cur = _num(cur_opp.get("active_since")) if cur_opp is not None else None
            _ep_cur = _ep_cur or (_num(cur_opp.get("first_seen")) if cur_opp is not None else None)
            if (cur_opp is None or _opp_fingerprint(cur_opp) != fingerprint
                    or (ep_snap is not None and _ep_cur is not None and _ep_cur != ep_snap)):
                raise KeyError("opportunity_not_found")
            try:
                row = self._imj().create(new_row)
            except Exception as e:
                raise IncorrectMatchJournalError(
                    f"incorrect-match journal intent zlyhal pred efektom: {_err_str(e)}") from e
            created_rid = row["report_id"]
        return self._im_drive(created_rid, replayed=False)

    def _terminal_reason(self, opp: dict, now: float) -> tuple[str, str]:
        """Jeden priechod: (ľudský dôvod, stabilná príčina). Dôvod tvrdí len
        pozorované: stream/zápas/trh/výber, ktorý v aktuálnom pohľade nie je,
        je pozitívne lokálne pozorovaný fakt s vlastným kódom (*_not_observed);
        čo pohľad nedokazuje (upstream stiahnutie, ROI, exspirácia bez času
        potvrdenia), sa netvrdí. Fallback ``scan_combination_absent`` len keď žiadna kontrola
        nedala dôkaz (všetky nohy sedia, kombinácia nie je v skene)."""
        return self._leg_terminal(opp, now) or (
            "kombinácia už nie je v aktuálnom skene; "
            "bez priameho merania zisku/ceny príčina nie je známa", SCAN_ABSENT_CAUSE)

    def _leg_terminal(self, opp: dict, now: float) -> tuple[str, str] | None:
        """Prvý pozorovaný dôvod, prečo niektorá noha nie je aktuálna; None = všetky nohy sedia."""
        for leg in opp["legs"]:
            who = leg["bookmaker"]
            v = next((s for s in self.hub.streams(leg["bookmaker"], now) if s.id == leg["source"]), None)
            if v is None:
                return (f"{who}: aktuálny pohľad nemá stream {leg['source']} "
                        "(stream tu a teraz nie je pozorovaný)", "stream_unavailable")
            if not v.available:
                why = "; ".join(str(x) for x in (getattr(v, "why", ()) or ())) or "nedostupný"
                return (f"{who}: stream {leg['source']} nie je aktuálne dostupný ({why})",
                        "stream_unavailable")
            if self.hub.family(leg["bookmaker"])["family"] != leg.get("family"):
                return (f"{who}: rodina stávkovky už nie je overená", "family_changed")
            tr = self.hub.track((leg["bookmaker"], leg["source"], leg["fixture"]))
            if tr is None:
                return (f"{who}: zápas {leg['fixture']} sa v aktuálnom pohľade nepozoruje "
                        "(tracker nemá záznam)", "fixture_not_observed")
            if tr.removed_at is not None:
                return (f"{who}: zápas {leg['fixture']} už nie je v aktuálnej tracker ponuke",
                        "fixture_not_observed")
            fx = tr.fx
            if fx.live != opp["live"]:
                return (f"{who}: zápas prešiel do LIVE", "started") if not opp["live"] \
                    else (f"{who}: zápas skončil LIVE fázu", "ended")
            start = _num(getattr(fx, "start", None))
            if not opp["live"] and start is not None and start <= now:
                return (f"{who}: zápas sa začal", "started")
            m = next((x for x in fx.markets if x.id == leg["market_id"]), None)
            if m is None:
                return (f"{who}: trh {leg['market_id']} sa v aktuálnom pohľade zápasu nepozoruje",
                        "market_not_observed")
            if m.status != "open":
                return (f"{who}: trh {'pozastavený' if m.status == 'suspended' else m.status}",
                        "market_suspended")
            s = next((x for x in m.selections if x.id == leg["selection_id"]), None)
            if s is None:
                return (f"{who}: výber {leg['selection_id']} sa v aktuálnom pohľade trhu nepozoruje",
                        "selection_not_observed")
            if s.status != "open" or not s.offered:
                return (f"{who}: výber nie je v ponuke ({s.status})", "selection_suspended")
            if s.price != leg["price"]:
                return (f"{who}: kurz sa zmenil {leg['price']} → {s.price}", "price_changed")
            confirmed, _prov = market_confirmed_at(fx, m, strict=True)
            if confirmed is None or not math.isfinite(confirmed):
                return (f"{who}: trh nemá overiteľný potvrdený čas; "
                        "expirácia týmto pohľadom nie je dokázaná", "confirmation_time_unavailable")
            ttl = m.max_age or fx.max_age
            if ttl is not None and math.isfinite(ttl) and ttl > 0 and now > confirmed + ttl:
                return (f"{who}: kurz expiroval (overiteľne potvrdený pred {now - confirmed:.0f} s)",
                        "quote_stale")
            if opp.get("max_age") and now - confirmed > opp["max_age"]:
                return (f"{who}: kurz starší než limit {opp['max_age']:.0f} s", "over_age")
        return None

    def _pending_rows(self, now: float, known: set[str] | None = None) -> tuple[list[dict], set[str]]:
        """Pred limitom vylúč skupiny z dráhy A aj z histórie Inspectora v TTL (vrátane zamietnutých)."""
        if self.history is None:
            return [], set()
        if known is None:
            with self._lock:
                known = {_history_group_key(o) for o in self.lanes["A"].opps.values()}
        since = now - (config.MAX_ODDS_AGE_MIN * 60 or 300.0)   # 0 = bez limitu kurzov; kandidát má vždy TTL 300 s
        try:
            rows = self.history.active_records("scanner", "scanner", since_last=since,
                                               exclude_producer="inspector", exclude_groups=known)
            return rows, known
        except Exception:
            log.warning("arb: čítanie kandidátov Scannera zlyhalo", exc_info=True)
            return [], set()

    def _pending(self, now: float, lane_opps, loaded=None) -> list[dict]:
        """Kandidáti Scannera, ktoré Inspector ešte neoveril: aktívna epizóda producenta `scanner`
        (posledný zápis ≤ TTL kandidáta – mŕtvy Scanner neostane navždy) a KAŽDÁ noha je práve teraz
        autoritatívne v natívnej ponuke za rovnaký kurz v TTL (`_leg_terminal` + `current_fixture`). Nikdy nie akčné."""
        max_age = config.MAX_ODDS_AGE_MIN * 60 or 300.0
        # _state drží zámok aj snímku Hubu. Bez prednačítaných dát tam nesmieme
        # znovu zamknúť dráhu ani čítať SQLite, a to ani pri prázdnej dráhe A.
        if loaded is None and self._lock.locked():
            return []
        # Dráha mohla počas čítania SQLite pribrať ďalšie skupiny.
        shown = {_history_group_key(o) for o in lane_opps}
        if loaded is None:
            loaded = self._pending_rows(now, shown) if shown else self._pending_rows(now)
        rows, known = loaded
        shown.update(known)
        families, out = {}, []
        for row in rows:
            rec = row["rec"]
            legs = rec.get("legs") or []
            ev = rec.get("event") or {}
            if (row["group_key"] in shown or ev.get("live") or not legs
                    or not all(l.get("bookmaker") and l.get("source") and l.get("fixture") and l.get("market_id")
                               and l.get("selection_id") for l in legs)):
                continue
            for l in legs:
                if l["bookmaker"] not in families:
                    families[l["bookmaker"]] = self.hub.family(l["bookmaker"])["family"]
            if any(families[l["bookmaker"]] is None for l in legs):    # neznáma/konfliktná rodina: Lane A ju vyraďuje
                continue
            probe = {"live": False, "max_age": max_age,
                     "legs": [{**l, "family": families[l["bookmaker"]]} for l in legs]}
            if self._leg_terminal(probe, now) is not None:   # niektorá noha už nie je aktuálna/overiteľná
                continue
            out_legs = []
            for l in legs:
                cur = self.hub.current_fixture(l["bookmaker"], l["source"], l["fixture"], now, market_id=l["market_id"])
                m = cur and next((x for x in cur[0].markets if x.id == l["market_id"]), None)
                if m is None:                      # prúd už nie je autorita trhu alebo trh medzitým zmizol
                    break
                out_legs.append({"bookmaker": l["bookmaker"], "outcome": l.get("outcome"), "price": l.get("price"),
                                 "source": l["source"], "fixture": l["fixture"], "market_id": l["market_id"],
                                 "selection_id": l["selection_id"], "confirmed_at": m.confirmed_at or cur[0].confirmed_at})
            else:
                out.append({"key": rec.get("key"), "group_key": row["group_key"], "episode_id": row["episode_id"],
                            "producer": "scanner", "verification": "pending", "actionable": False, "live": False,
                            "since": row["since"], "last_seen": row["last_seen"], "profit": rec.get("profit"),
                            "market": rec.get("market"), "label": market_label(rec.get("market") or ""),
                            "event": ev, "legs": out_legs, "identity_verified": bool(rec.get("identity_verified")),
                            "settlement": rec.get("settlement"), "klass": rec.get("klass"),
                            "publication_verified": False})     # čakajúci nikdy nie overený, nech zapísal čokoľvek
                shown.add(row["group_key"])        # rows: najnovší `last` prvý → jedna karta na skupinu
        return out

    def leg_view(self, book, source, fid, mid, sid):
        """Native navigation evidence only. Never run a lane or confirm an opportunity."""
        if not fid or source not in ("prematch", "prematch-cdp"):
            return {}
        now = self._clock()
        with self.hub.snapshot(now):
            current = mid and self.hub.current_fixture(book, source, fid, now, market_id=mid)
            row = current or self.hub.current_fixture(book, source, fid, now)
            if not row:
                return {}
            fx, deadline, _ = row
            url = _prematch_event_url(book, fx)
            if not url or fx.id != fid:
                return {}
            result = dict(event_url=url, event_name=fx.name, native_start=fx.start, sport=fx.sport,
                          native_competition=fx.competition, competition_id=fx.competition_id)
            if current and (deadline or 0) > now and sid and fx.start and fx.start > now:
                pairs = [(m, s) for m in fx.markets if m.id == mid and m.status == OPEN
                         for s in m.selections if s.id == sid and s.offered]
                if len(pairs) == 1:
                    m, s = pairs[0]
                    if book == "Stake" and (m.extra.get("conflicting_instances") or
                            (m.type_id in {"10", "29", "75", "95", "419"} and m.extra.get("specifiers") != "")):
                        return result
                    result.update(market_name=m.name, selection_name=s.name, type_id=m.type_id,
                                  price=s.price, selection_long=s.extra.get("long_name"), role=s.role)
            return result

    def pending_view(self) -> dict:
        """Read-only `/api/arb/pending`: bez revalidácie, bez zápisu histórie (na rozdiel od `state()`)."""
        now = self._clock()
        rows = self._pending_rows(now)
        with self._lock:
            lane_opps = list(self.lanes["A"].opps.values())
        with self.hub.snapshot(now):
            return {"now": now, "running": self.running, "pending": self._pending(now, lane_opps, rows)}

    # ------------------------------------------------------------------ stav pre API

    def _history_context(self, now: float, lanes_meta: dict[str, list[tuple[str, str, float]]]) -> dict[str, dict]:
        """Batch read-only SQLite fetch for return_info, lifecycle, and prep_stats (never under _lock)."""
        hist = getattr(self, "history", None)
        if hist is None or not callable(getattr(hist, "active_episode_context", None)):
            return {}
        out: dict[str, dict] = {}
        for lane_key, rows_meta in lanes_meta.items():
            try:
                out[lane_key] = hist.active_episode_context(
                    rows_meta, producer="inspector", lane=lane_key, now=now,
                )
            except Exception:
                log.warning("arb: čítanie kontextu histórie pre dráhu %s zlyhalo", lane_key, exc_info=True)
        return out

    def state(self) -> dict:
        while True:
            with self._lock:
                generation = self.runs
                lanes_meta = {
                    lk: [
                        (_history_group_key(o), str(o.get("key") or ""),
                         float(_num(o.get("active_since")) or _num(o.get("first_seen")) or 0.0))
                        for o in lane.opps.values()
                    ]
                    for lk, lane in self.lanes.items()
                }
            now = self._clock()
            evidence = evidence_snapshot(now=now)             # I/O registra: nikdy pod zámkom
            pending_rows = self._pending_rows(now, {gk for gk, _, _ in lanes_meta["A"]})
            history_ctx = self._history_context(now, lanes_meta)
            with self._lock:
                if generation == self.runs:
                    return self._state(now, evidence, pending_rows, history_ctx=history_ctx)

    def _state(self, now, evidence, pending_rows=None, *, history_ctx: dict[str, dict] | None = None) -> dict:
        changes = []
        with self.hub.snapshot(now) as snapshot:
            el = self.eligibility()
            family = {bk: fam for fam, members in el["families"].items() for bk in members}
            cache = {}

            def stamps_for():
                if "rows" not in cache:
                    rows = confidence.witness_snapshot(snapshot, family)
                    cache["rows"] = {live: confidence.stamp_index(confidence.stamp(rows[live])) for live in (False, True)}
                return cache["rows"]

            for key, lane in self.lanes.items():
                if not self._archive_ram_blocked():
                    changes += [(key, o) for o in lane.revalidate(now, evidence, family, stamps_for)]
            # v tej istej snímke: prúdy z jej cache, nie nové skladanie pri každej nohe
            pending = self._pending(now, list(self.lanes["A"].opps.values()), pending_rows)
        self._finish(changes, None)
        lane_a, lane_b = self.lanes["A"], self.lanes.get("B")
        state = self.profiles.snapshot()
        with self._stats_lock:
            comparison = self.compare.view(now)
        _hist_stats, _archive_view = self._history_view()
        ctx_map = history_ctx if history_ctx is not None else {}
        ctx_a = ctx_map.get("A")
        ctx_b = ctx_map.get("B")
        opps_a = lane_a.view(self.running, history_ctx=(ctx_a if ctx_a is not None else {}))
        prep_stats = (ctx_a.get("prep_stats") if isinstance(ctx_a, dict) and ctx_a.get("prep_stats") is not None
                      else _empty_prep_stats())
        feasibility_summary = {
            "total": len(opps_a),
            "realizable_count": sum(1 for o in opps_a if o.get("realizable") is True),
            "math_valid_count": sum(1 for o in opps_a
                                    if (o.get("feasibility") or {}).get("math", {}).get("valid") is True),
            "verification_valid_count": sum(1 for o in opps_a
                                            if (o.get("feasibility") or {}).get("verification", {}).get("valid") is True),
            "technical_valid_count": sum(1 for o in opps_a
                                         if (o.get("feasibility") or {}).get("technical", {}).get("valid") is True),
        }
        return {"now": now, "running": self.running, "params": self.params,
                "started_at": self.started_at, "stopped_at": self.stopped_at, "last_run": lane_a.last_run,
                "runs": lane_a.runs, "error": self.error or lane_a.error, "counts": lane_a.last_counts,
                "eligibility": el, "opportunities": opps_a,
                "pending": pending,
                "prep_stats": prep_stats,
                "feasibility_summary": feasibility_summary,
                "lanes": {key: {"profile": lane.profile, "last_run": lane.last_run, "runs": lane.runs,
                                "error": lane.error, "counts": lane.last_counts, "last_input": lane.last_input,
                                "opportunities": (lane.view(self.running, history_ctx=(ctx_b if ctx_b is not None else {}))
                                                  if key == "B" else None)}
                          for key, lane in self.lanes.items()},
                "comparison": comparison,
                "profiles": {"state": state, "error": self.profiles.error, "path": self.profiles.path,
                             "params": {k: {"default": v[0], "min": v[1], "max": v[2], "layer": v[3], "label": v[4]}
                                        for k, v in match_profiles.PARAMS.items()},
                             "presets": {k: {"name": n, "params": match_profiles.normalize(p)}
                                         for k, (n, p) in match_profiles.PRESETS.items()},
                             "scanner": self.consistency(state, now),
                             "shadow_running": lane_b is not None and self.running},
                "guard": self.guard.view(),
                "revalidator": self.revalidator.stats() if self.revalidator is not None else None,
                "telegram": (self.telegram_alerter.stats_snapshot()
                             if hasattr(getattr(self, "telegram_alerter", None), "stats_snapshot") else None),
                "history": _hist_stats,
                "archive_writer": _archive_view,
                "config": {"min_profit": config.MIN_PROFIT, "live_min_profit": config.LIVE_MIN_PROFIT,
                           "stake": self.params["stake"], "round_to": config.STAKE_ROUND,
                           "max_age_prematch_sec": config.MAX_ODDS_AGE_MIN * 60 or None,
                           "max_age_live_sec": config.LIVE_MAX_AGE_SEC or None,
                           "live_sports": list(config.LIVE_SPORTS)}}
