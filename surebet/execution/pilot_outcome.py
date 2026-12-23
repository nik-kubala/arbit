"""One outcome taxonomy for pilot attempts, computed on read so that historical rows need no migration.

``market``: the offer moved, nothing to fix. ``guard``: an account or host guard stopped us.
``technical``: our adapter failed. ``access``: the bookmaker's gate. Unknown reasons are ``technical``:
an unexplained failure must never look like an ordinary market move.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
import re
from typing import Any

SUCCESS, MARKET, GUARD, TECHNICAL, ACCESS, RUNNING = "success", "market", "guard", "technical", "access", "running"

OUTCOME_CATEGORIES: dict[str, str] = {
    SUCCESS: "Dokončené",
    MARKET: "Zmena trhu",
    GUARD: "Účet / ochrana",
    TECHNICAL: "Technická chyba",
    ACCESS: "Prístupová brána",
}

# First match wins: gates before session loss, a specific cause before its generic wrapper.
_RULES: tuple[tuple[re.Pattern[str], str, str, str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), category, code, label)
    for pattern, category, code, label in (
        (r"captcha|turnstile", ACCESS, "captcha", "Stránka žiada overenie CAPTCHA"),
        (r"\b2fa|2fa_|two_factor|verification_input|challenge", ACCESS, "challenge_2fa", "Stránka žiada dodatočné overenie"),
        (r"cloudflare|\bwaf\b|waf_|http_40[137]\b|http_429|geo_block|access_denied|cf.mitigated",
         ACCESS, "access_denied", "Stávkovka odmietla prístup"),
        (r"exec-brokeri|single_flight_busy|bookmaker_operation_busy|broker_thread_exhausted",
         GUARD, "exec_broker_busy", "Exec-broker práve pracoval na inom pokuse"),
        (r"cpu psi|cpu_psi", GUARD, "cpu_psi_guard", "Server bol vyťažený (CPU)"),
        (r"memavailable|mem_guard|mem_low", GUARD, "mem_guard", "Server mal málo voľnej pamäte"),
        (r"insufficient_balance|balance below", GUARD, "insufficient_balance", "Zostatok nestačí na vklad"),
        (r"cleanup_incomplete|clear_betslip|betslip_clear|betslip_still_not_empty|broker_clear|adapter_clear",
         TECHNICAL, "clear_betslip_failed", "Tiket sa nepodarilo vyčistiť"),
        (r"betslip_has_existing_legs|betslip_has_remove_control|betslip_count_nonzero|betslip_not_empty",
         TECHNICAL, "betslip_not_empty", "Tiket nebol prázdny, ostal na ňom starší výber"),
        (r"session_unhealthy:logged_out|session_logged_out|session_not_logged_in|not_logged_in",
         GUARD, "session_logged_out", "Účet bol odhlásený"),
        (r"session_unhealthy|unconfirmed session", GUARD, "session_unverified", "Prihlásenie sa nepodarilo overiť"),
        (r"leg_unverified", TECHNICAL, "betslip_leg_unverified", "Výber na tikete sa nedal overiť"),
        (r"kickoff_too_close", MARKET, "kickoff_too_close", "Do začiatku zápasu ostávalo menej ako 15 s"),
        (r"suspended|selection_locked", MARKET, "selection_suspended", "Stávkovka trh pozastavila"),
        (r"live_odds_shift|barrier_combined_live_odds|odds_dropped|odds_shift|odds_unverified_before_click|reprepare_drift",
         MARKET, "odds_dropped", "Kurz sa pohol a zisk zanikol"),
        (r"submit_amount_mismatch|stake_amount_mismatch", TECHNICAL, "submit_amount_mismatch", "Suma na tlačidle nesedela s vkladom"),
        (r"odds_policy", GUARD, "odds_policy_unproven", "Nastavenie zmeny kurzu na tikete nie je overené"),
        (r"stake_cap|capped", MARKET, "stake_capped", "Stávkovka znížila maximálny vklad"),
        (r"oo_frame_invalidated|frame_chain|frame_changed", TECHNICAL, "oo_frame_invalidated",
         "Rám s ponukou sa počas čítania vymenil"),
        (r"hit_target|unclickable|click target changed|occluded", TECHNICAL, "hit_target_blocked",
         "Klik zablokoval iný prvok stránky"),
        (r"betslip_leg_selection_mismatch|selection_ambiguous|identity_(?:mismatch|changed)|changed_before|leg_changed",
         TECHNICAL, "betslip_leg_selection_mismatch", "Výber na tikete sa nezhodoval so zadaním"),
        (r"match_detail_not_loaded", TECHNICAL, "match_detail_not_loaded", "Detail zápasu sa nenačítal"),
        (r"market_not_found", TECHNICAL, "market_not_found", "Trh sa na stránke nenašiel"),
        (r"selection_not_found", TECHNICAL, "selection_not_found", "Výber sa na stránke nenašiel"),
        (r"leg_count", TECHNICAL, "unexpected_leg_count", "Na tikete bol nečakaný počet výberov"),
        (r"payout", TECHNICAL, "payout_mismatch", "Možná výhra nesedela s kurzom"),
        (r"live_odds_missing", TECHNICAL, "odds_unreadable", "Kurz na tikete sa nedal prečítať"),
        (r"stake_", TECHNICAL, "stake_input_failed", "Vklad sa nepodarilo vyplniť"),
        (r"cdp|timed out|timeout", TECHNICAL, "cdp_timeout", "Prehliadač neodpovedal včas"),
        (r"navigation|http_5\d\d|transport", TECHNICAL, "navigation_failed", "Stránka zápasu sa nenačítala"),
        (r"pilot_halted|kill_switch|dry_run_disabled|live_disabled|master_env|single_dry_run|reservation_day",
         GUARD, "policy_stop", "Pilot bol počas pokusu zastavený"),
    )
)

_LEG_OK = frozenset({"READY", "NOT_RUN", "SKIPPED", "DRY_RUN_HALT", "ACCEPTED", ""})


def _legs(row: Mapping[str, Any], waterfall: Mapping[str, Any]) -> list[tuple[int, str, str, str]]:
    raw = waterfall.get("legs")
    details = raw if isinstance(raw, Mapping) else {}
    out = []
    for n in (1, 2):
        summary = row.get(f"leg{n}")
        summary = summary if isinstance(summary, Mapping) else {}
        book = str(row.get(f"leg{n}_bookmaker") or summary.get("bookmaker") or waterfall.get(f"leg{n}_bookmaker") or "")
        leg = details.get(book)
        leg = leg if isinstance(leg, Mapping) else {}
        out.append((n, book, str(leg.get("outcome") or summary.get("outcome") or "").upper(), str(leg.get("reason") or "")))
    return out


def classify_attempt(row: Mapping[str, Any], waterfall: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Classify a ``pilot_attempts`` row or an audit summary into the stable outcome taxonomy."""
    status = str(row.get("status") or "").upper()
    reason = str(row.get("reason") or row.get("error_message") or row.get("error") or "")
    category, code, label = TECHNICAL, "unknown_failure", "Neznáma technická chyba"
    if status in ("DRY_RUN_COMPLETE", "HEDGED"):
        category, code, label = SUCCESS, status.lower(), "Obe nohy pripravené" if status == "DRY_RUN_COMPLETE" else "Zaistené"
    elif status == "IN_PROGRESS":
        category, code, label = RUNNING, "in_progress", "Prebieha"
    elif status == "STORNO_CONFIRMED":
        category, code, label = GUARD, "storno_confirmed", "Prvá noha bola stornovaná"
    else:
        for pattern, cat, rule_code, text in _RULES:
            if pattern.search(reason):
                category, code, label = cat, rule_code, text
                break
    leg = book = None
    if category not in (SUCCESS, RUNNING):
        legs = _legs(row, waterfall if isinstance(waterfall, Mapping) else {})
        prefix = re.match(r"leg([12])_", reason)
        # The engine reports one leg's reason. Prefer that leg, then the one that moved or failed.
        moved = [x for x in legs if "ODDS_SHIFTED" == x[2]]
        failed = [x for x in legs if x[2] not in _LEG_OK and not x[2].startswith("ODDS_SHIFTED")]
        exact = [x for x in legs if x[3] and x[3] == reason]
        named = [x for x in legs if prefix and x[0] == int(prefix[1])]
        hit = next(iter(exact or (moved if code == "odds_dropped" else failed) or named or failed), None)
        if hit and hit[1]:
            leg, book = hit[0], hit[1]
    return {"category": category, "category_label_sk": OUTCOME_CATEGORIES.get(category, label),
            "code": code, "reason_sk": label, "leg": leg, "bookmaker": book}


def summarize_outcomes(outcomes: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Completion over all finished attempts; adapter reliability over those the adapters completed or failed.

    Market moves, account/host guards and bookmaker gates say nothing about our adapters.
    """
    counts = Counter(o["category"] for o in outcomes if o["category"] != RUNNING)
    total, done = sum(counts.values()), counts[SUCCESS]
    eligible = done + counts[TECHNICAL]
    return {
        "total": total,
        "by_category": {c: counts[c] for c in OUTCOME_CATEGORIES},
        "completed": done,
        "completion_pct": round(100 * done / total, 1) if total else None,
        "reliability_eligible": eligible,
        "technical_reliability_pct": round(100 * done / eligible, 1) if eligible else None,
    }


__all__ = ["OUTCOME_CATEGORIES", "classify_attempt", "summarize_outcomes"]
