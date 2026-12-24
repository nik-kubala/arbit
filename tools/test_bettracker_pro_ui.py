"""Headless Chromium Desktop (1440x900) & Mobile (390x844) UI tests for BetTracker Pro.

Covers all 6 BetTracker Pro UI features under the EXACT production BetTracker CSP:
  1. Centrum pripravenosti (Readiness Center — Idea #4) + header backup metadata
  2. Bankroll & True Drawdown Control Panel + gubbing relabeling (Idea #8)
  3. Unfinished & Uncertain Operations Action Center, zero auto-retry (Idea #9)
  4. Expected vs. Realized Arbitrage P/L Attribution, no final P/L on unsettled ops (Idea #10)
  5. Offline Bookmaker Statement CSV/XLSX Import & Reconciliation Preview/Confirm (Idea #14)
  6. Quick UI Fixes: server-side audit filters, rejected-ticket drilldown,
     1-52 week selector, backup metadata badge, open-review age badges (Idea 6.5)

Asserts zero browser console errors (including CSP violations), zero uncaught pageerrors,
zero external network egress, zero horizontal overflow on desktop & mobile, and complete
DOM/state wipe on lock.

Run: python3 -B tools/test_bettracker_pro_ui.py [screenshot_dir]
"""
import base64
import json
import os
import shutil
import sys
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "surebet/inspector/static/bettracker.js").read_text()
CSS = (ROOT / "surebet/inspector/static/bettracker.css").read_text()
HTML = (ROOT / "surebet/inspector/static/bettracker.html").read_text()
EUR_JS = (ROOT / "surebet/inspector/redesign/static/bettracker_eur_ledger.js").read_text()

PRODUCTION_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    "connect-src 'self' http://127.0.0.1:18791; base-uri 'none'; "
    "frame-ancestors 'none'; form-action 'none'"
)
VIEWPORTS = (
    {"width": 1440, "height": 900},
    {"width": 390, "height": 844},
)
KEY = "b" * 64
NOW_US = 1797331200_000_000


def chromium_exe(pw):
    for c in (
        os.environ.get("CHROME_FOR_TESTING"),
        pw.chromium.executable_path,
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        shutil.which("google-chrome"),
        shutil.which("chromium"),
    ):
        if c and Path(c).is_file():
            return c
    raise RuntimeError("No Chromium found")


def make_fixtures(*, backup_verified=True):
    backup_meta = {
        "configured": True,
        "backup_dir_ok": True,
        "verified": backup_verified,
        "latest_filename": "book-20261215-040000.db" if backup_verified else None,
        "verified_at_us": NOW_US - 3600_000_000 if backup_verified else None,
        "age_seconds": 3600 if backup_verified else None,
        "last_seq": 42 if backup_verified else 0,
        "size_bytes": 131072 if backup_verified else 0,
        "sha256_prefix": "a1b2c3d4e5f6" if backup_verified else None,
        "verify_status": "verified" if backup_verified else "missing",
        "verify_error": None if backup_verified else "Nebola nájdená žiadna overená záloha.",
        "verified_count": 7 if backup_verified else 0,
        "max_age_hours": 36,
        "remediation": [] if backup_verified else [
            {"code": "run_backup", "title": "Vytvoriť overenú zálohu",
             "detail": "Spusť denné zálohovanie a over prítomnosť --bettracker-backups.",
             "command": "surebet-bettracker-backup backup"}
        ],
    }

    accounts = [
        {
            "id": "acc-fortuna-1", "book": "fortuna", "alias": "hlavny",
            "currency": "EUR", "scale": 2, "version": 4, "status": "active",
            "rev": 2, "reconciled_us": NOW_US - 1800_000_000,
            "cash": 125000, "held": 5000, "held_by_kind": {"unknown": 5000},
            "turnover_day": 15000, "turnover_week": 62000, "open_cost": 18000,
            "available": 120000, "binding": "exposure_max",
            "limits": [
                {"account": "acc-fortuna-1", "field": "exposure_max", "required": 500, "remaining": 40000, "binding": True},
                {"account": "acc-fortuna-1", "field": "budget_day", "required": 500, "remaining": 22000, "binding": False},
            ],
            "max_minor": 40000, "eligible": True, "reasons": [],
            "rules": {
                "turnover_day": 100000, "turnover_week": 400000, "stake_min": 500, "stake_max": 25000,
                "step": 100, "preferred_step": 500, "exposure_max": 60000, "budget_day": 30000,
                "budget_week": 100000, "cash_floor": 10000, "reserve_buffer": 5000,
                "op_bankroll_bp": 1500, "partial_loss_max": 10000, "odds_min": "1.2",
                "odds_max": "8", "max_balance_age_s": 86400, "min_roi_bp": 100,
                "health_weeks": 4, "profit_threshold": 50000, "health_action": "review",
                "payout_verified": True,
            },
            "health": {
                "alert_kind": "profit_limit_risk",
                "semantic_label": "Riziko limitu zisku / obmedzenia (gubbing)",
                "profit_threshold_minor": 50000, "health_weeks": 4,
                "action": "review", "triggered": True, "needs_review": True, "blocked": False,
                "weeks": [{
                    "from": NOW_US - 7 * 86400_000_000, "to": NOW_US,
                    "pnl": 58400, "settled_cost": 210000, "turnover": 220000,
                    "roi_bp": 2781, "samples": 12, "accepted": 11, "rejected": 1, "unknown": 0,
                    "active_us": 36000_000_000, "policy_changes": 0, "status_changes": 0,
                    "triggered": True, "review": "health:2:1765190400000000:abcd",
                }],
                "month": None,
            },
            "cancellation": "unconfirmed",
            "auto_blockers": ["manual_only", "no_provider_permit"],
        },
        {
            "id": "acc-tipos-1", "book": "tipos", "alias": "sekundarny",
            "currency": "EUR", "scale": 2, "version": 2, "status": "reconcile",
            "rev": 1, "reconciled_us": NOW_US - 172800_000_000,
            "cash": 84000, "held": 0, "held_by_kind": {},
            "turnover_day": 8000, "turnover_week": 30000, "open_cost": 12000,
            "available": 84000, "binding": "reconciled_us", "limits": [],
            "max_minor": 0, "eligible": False,
            "reasons": [{"account": "acc-tipos-1", "field": "reconciled_us", "required": 86400000000, "remaining": 0}],
            "rules": {
                "turnover_day": 50000, "turnover_week": 200000, "stake_min": 500, "stake_max": 15000,
                "step": 100, "preferred_step": 500, "exposure_max": 40000, "budget_day": 20000,
                "budget_week": 80000, "cash_floor": 10000, "reserve_buffer": 5000,
                "op_bankroll_bp": 1500, "partial_loss_max": 8000, "odds_min": "1.2",
                "odds_max": "8", "max_balance_age_s": 86400, "min_roi_bp": 100,
                "health_weeks": 2, "profit_threshold": 30000, "health_action": "report",
                "payout_verified": False,
            },
            "health": {
                "alert_kind": "profit_limit_risk",
                "semantic_label": "Riziko limitu zisku / obmedzenia (gubbing)",
                "profit_threshold_minor": 30000, "health_weeks": 2,
                "action": "report", "triggered": False, "needs_review": False, "blocked": False,
                "weeks": [], "month": None,
            },
            "cancellation": "unconfirmed",
            "auto_blockers": ["manual_only"],
        },
    ]

    overview = {
        "as_of_us": NOW_US, "mode": "MANUAL", "control": 3, "last_seq": 42,
        "stopped": False, "restore_pending": False,
        "backup_verified": backup_verified, "backup_meta": backup_meta,
        "accounts": accounts,
        "totals_by_currency": [{
            "currency": "EUR", "scale": 2, "cash": 209000, "held": 5000,
            "open_cost": 30000, "available": 204000, "capital": 239000,
        }],
        "alerts": [
            {
                "id": "rev-1", "account": "acc-fortuna-1", "op": None, "ticket": None,
                "reason": "health:2:1765190400000000:abcd", "opened_seq": 31,
                "opened_us": NOW_US - 95000_000_000, "age_seconds": 95000, "overdue": True,
                "due_us": NOW_US - 8600_000_000, "category": "open_review",
                "severity": "high", "amount_at_risk_minor": None, "elapsed_wait_seconds": 95000,
                "exact_next_manual_check": "Skontroluj riziko limitovania účtu FortunaSK a zapíš vyriešenie revízie.",
                "target_view": "accounts", "auto_retry_allowed": False,
            },
        ],
    }

    daily = {
        "timezone": "Europe/Bratislava", "date": "2026-12-15",
        "from_us": NOW_US - 43200_000_000, "to_us": NOW_US + 43200_000_000,
        "as_of_us": NOW_US, "as_of_seq": 42,
        "backup_verified": backup_verified, "backup_meta": backup_meta, "stopped": False,
        "policy": {"leg_limit": 250, "daily_limit": 8, "daily_cap": 1000, "start": "08:00",
                   "end": "22:00", "spacing": 0, "two_only": True, "stake": 100},
        "placed_vs_limit": {"count": 3, "limit": 8, "remaining": 5, "exceeded": False},
        "expected_roi_pct": "3.85", "expected_n": 2,
        "totals_by_currency": [{
            "currency": "EUR", "scale": 2, "pnl_minor": 1840, "settled_cost_minor": 48000,
            "roi_pct": "3.83", "turnover_minor": 63000, "net_turnover": 63000,
            "avg_stake_minor": 21000, "accepted": 3, "rejected": 1,
            "rejected_volume_minor": 4500, "unknown_count": 1, "unknown_volume_minor": 5000,
            "failed_count": 1, "cancelled_count": 0, "cancelled_cost_minor": 0,
            "refunds_count": 0, "voids_count": 0, "cashouts_count": 0, "credits_count": 2,
            "fees_minor": 120, "open_count": 2, "open_stake_minor": 30000,
            "active_exposure_minor": 35000,
        }],
        "accounts": [], "same_direction_unknown_count": 0,
    }

    readiness = {
        "as_of_us": NOW_US, "as_of_seq": 42, "mode": "MANUAL",
        "mode_label": "MANUAL_BACKUP_VERIFIED" if backup_verified else "MANUAL_FACTS_ONLY",
        "stopped": False, "restore_pending": False, "new_exposure_allowed": backup_verified,
        "backup": backup_meta,
        "accounts_readiness": [
            {
                "account": "acc-fortuna-1", "book": "fortuna", "alias": "hlavny",
                "currency": "EUR", "scale": 2, "status": "active", "eligible": True,
                "statement_fresh": True, "reconciled_us": NOW_US - 1800_000_000,
                "balance_age_seconds": 1800, "max_balance_age_s": 86400,
                "payout_verified": True, "has_policy": True,
                "open_reviews": 1, "unknown_tickets": 1, "blockers": [],
            },
            {
                "account": "acc-tipos-1", "book": "tipos", "alias": "sekundarny",
                "currency": "EUR", "scale": 2, "status": "reconcile", "eligible": False,
                "statement_fresh": False, "reconciled_us": NOW_US - 172800_000_000,
                "balance_age_seconds": 172800, "max_balance_age_s": 86400,
                "payout_verified": False, "has_policy": True,
                "open_reviews": 0, "unknown_tickets": 0,
                "blockers": [
                    {"code": "stale_balance", "label": "Výpis starší než 24 h", "remediation": "Porovnaj výpis.", "target_view": "statements", "target_id": "acc-tipos-1"},
                    {"code": "payout_unverified", "label": "Vyplácanie neoverené", "remediation": "Over pravidlá.", "target_view": "accounts", "target_id": "acc-tipos-1"},
                ],
            },
        ],
        "checks": [
            {
                "id": "backup_verified", "ok": backup_verified,
                "severity": "ok" if backup_verified else "critical",
                "title": "Overená denná záloha (immutable restore)",
                "detail": "Posledná záloha book-20261215-040000.db prešla SHA-256 aj PRAGMA integrity_check." if backup_verified else "Chýba overená záloha — nová expozícia je zablokovaná.",
                "remediation": "" if backup_verified else "Spusť surebet-bettracker-backup.",
                "target_view": "overview",
            },
            {
                "id": "statement_freshness", "ok": False, "severity": "warn",
                "title": "Čerstvosť výpisov účtov",
                "detail": "1 z 2 kont (Tipos · sekundarny) má zastaraný zostatok.",
                "remediation": "Nahraj aktuálny CSV/XLSX výpis alebo zapíš reconcile.",
                "target_view": "statements",
            },
            {
                "id": "payout_rules", "ok": False, "severity": "warn",
                "title": "Overenie pravidiel vyplácania",
                "detail": "Tipos · sekundarny nemá potvrdené payout_verified.",
                "remediation": "Skontroluj podmienky vyplácania v Kontách a pravidlách.",
                "target_view": "accounts",
            },
        ],
        "remediation_steps": [
            {
                "priority": 1, "code": "reconcile_tipos",
                "title": "Zosúladiť výpis pre Tipos · sekundarny",
                "action_text": "Importuj CSV/XLSX výpis alebo porovnaj zostatok v Kontách a pravidlách.",
                "target_view": "statements", "target_id": "acc-tipos-1",
            },
        ],
    }

    actions = {
        "as_of_us": NOW_US, "as_of_seq": 42, "stopped": False, "restore_pending": False,
        "counts": {
            "total": 4, "critical": 1, "high": 2, "medium": 1,
            "unknown_submission": 1, "partial_leg_fill": 1, "settled_unpaid": 1,
            "stale_balance": 1, "open_review": 0, "backup_required": 0 if backup_verified else 1,
        },
        "items": [
            {
                "id": "act-unk-1", "category": "unknown_submission", "severity": "critical",
                "priority_rank": 1, "title": "Neznámy výsledok podania tiketu",
                "reason": "submission_unknown", "op_id": "op-open-99", "ticket_id": "tk-unk-1",
                "account_id": "acc-fortuna-1", "review_id": None, "book": "fortuna",
                "currency": "EUR", "scale": 2, "amount_at_risk_minor": 5000,
                "elapsed_wait_seconds": 1080, "opened_us": NOW_US - 1080_000_000,
                "due_us": NOW_US - 120_000_000, "overdue": True,
                "exact_next_manual_check": "Otvor históriu účtu FortunaSK, over či existuje tiket s rovnakým časom/vkladom a ručne zapíš prijatie alebo odmietnutie. Nikdy nepodávaj znova.",
                "target_view": "operation", "auto_retry_allowed": False,
            },
            {
                "id": "act-part-1", "category": "partial_leg_fill", "severity": "high",
                "priority_rank": 2, "title": "Čiastočne vyplnená arbitráž (1/2 nôh)",
                "reason": "partially_submitted", "op_id": "op-open-99", "ticket_id": None,
                "account_id": "acc-fortuna-1", "review_id": None, "book": "fortuna",
                "currency": "EUR", "scale": 2, "amount_at_risk_minor": 12000,
                "elapsed_wait_seconds": 640, "opened_us": NOW_US - 640_000_000,
                "due_us": None, "overdue": False,
                "exact_next_manual_check": "Prepočítaj riziko druhej nohy (continuation) po vyjasnení neistej nohy.",
                "target_view": "operation", "auto_retry_allowed": False,
            },
            {
                "id": "act-unpaid-1", "category": "settled_unpaid", "severity": "high",
                "priority_rank": 3, "title": "Vyhodnotený tiket čaká na pripísanie platby",
                "reason": "credit_pending", "op_id": "op-open-99", "ticket_id": "tk-cred-2",
                "account_id": "acc-tipos-1", "review_id": None, "book": "tipos",
                "currency": "EUR", "scale": 2, "amount_at_risk_minor": 18000,
                "elapsed_wait_seconds": 7500, "opened_us": NOW_US - 7500_000_000,
                "due_us": None, "overdue": False,
                "exact_next_manual_check": "Skontroluj transakčnú históriu Tipos a po pripísaní zapíš platbu (credit) podľa dokladu.",
                "target_view": "operation", "auto_retry_allowed": False,
            },
            {
                "id": "act-stale-1", "category": "stale_balance", "severity": "medium",
                "priority_rank": 4, "title": "Zastaraný výpis zostatku",
                "reason": "stale_balance", "op_id": None, "ticket_id": None,
                "account_id": "acc-tipos-1", "review_id": None, "book": "tipos",
                "currency": "EUR", "scale": 2, "amount_at_risk_minor": None,
                "elapsed_wait_seconds": 172800, "opened_us": NOW_US - 172800_000_000,
                "due_us": NOW_US - 86400_000_000, "overdue": True,
                "exact_next_manual_check": "Stiahni výpis Tipos a porovnaj zostatok C v Kontách a pravidlách alebo cez Import výpisov.",
                "target_view": "accounts", "auto_retry_allowed": False,
            },
        ],
    }

    bankroll = {
        "as_of_us": NOW_US, "as_of_seq": 42, "timezone": "Europe/Bratislava",
        "by_currency": [{
            "currency": "EUR", "scale": 2,
            "cash_minor": 209000, "held_minor": 5000, "available_minor": 204000,
            "locked_open_bets_minor": 30000, "capital_minor": 239000,
            "worst_case_open_exposure_minor": 17000, "exposure_bounded": True,
            "net_cashflows_minor": 200000, "opening_minor": 250000,
            "deposits_minor": 50000, "withdrawals_minor": -100000,
            "transfers_minor": 0, "adjustments_minor": 0,
            "realized_betting_pnl_minor": 39000, "reopen_debits_minor": 0,
            "betting_equity_minor": 39000, "peak_betting_equity_minor": 43500,
            "current_drawdown_minor": 4500, "current_drawdown_bps": 1034, "current_drawdown_pct": "10.34",
            "max_drawdown_minor": 6200, "max_drawdown_bps": 1425, "max_drawdown_pct": "14.25",
            "max_drawdown_peak_us": NOW_US - 10 * 86400_000_000,
            "max_drawdown_trough_us": NOW_US - 6 * 86400_000_000,
            "remaining_loss_budget_day_minor": 22000, "remaining_loss_budget_week_minor": 74000,
            "equity_curve": [
                {"at_us": NOW_US - 10 * 86400_000_000, "seq": 15, "betting_equity_minor": 43500, "drawdown_minor": 0},
                {"at_us": NOW_US - 6 * 86400_000_000, "seq": 28, "betting_equity_minor": 37300, "drawdown_minor": 6200},
                {"at_us": NOW_US - 3600_000_000, "seq": 42, "betting_equity_minor": 39000, "drawdown_minor": 4500},
            ],
        }],
        "profit_limit_risk": [{
            "account": "acc-fortuna-1", "book": "fortuna", "alias": "hlavny",
            "currency": "EUR", "scale": 2, "alert_kind": "profit_limit_risk",
            "semantic_label": "Riziko limitu zisku / obmedzenia (gubbing)",
            "profit_threshold_minor": 50000, "health_weeks": 4,
            "action": "review", "triggered": True, "needs_review": True, "blocked": False,
            "weeks": [],
        }],
        "bookmaker_concentration": [
            {"book": "fortuna", "currency": "EUR", "scale": 2, "capital_minor": 143000, "locked_minor": 18000, "available_minor": 120000, "share_bps": 5983},
            {"book": "tipos", "currency": "EUR", "scale": 2, "capital_minor": 96000, "locked_minor": 12000, "available_minor": 84000, "share_bps": 4017},
        ],
        "match_concentration": [{
            "match_key": "slovan-sparta-20261215", "label": "Slovan – Sparta", "sport": "football",
            "start_us": NOW_US + 7200_000_000, "currency": "EUR", "scale": 2,
            "locked_minor": 30000, "worst_case_loss_minor": 17000, "bounded": True,
            "share_bps": 1255, "op_ids": ["op-open-99"],
        }],
        "unlock_schedule": [{
            "window": "0_6h", "label": "Do 6 hodín", "currency": "EUR", "scale": 2,
            "locked_minor": 30000, "ticket_count": 2, "op_ids": ["op-open-99"],
            "earliest_start_us": NOW_US + 7200_000_000,
        }],
    }

    attribution = {
        "as_of_us": NOW_US, "as_of_seq": 42, "timezone": "Europe/Bratislava",
        "summary_by_currency": [{
            "currency": "EUR", "scale": 2,
            "settled_ops_count": 1, "unsettled_ops_count": 1,
            "detection_expected_profit_minor": 520,
            "plan_expected_profit_minor": 476,
            "actual_realized_pnl_minor": 310,
            "total_delta_vs_plan_minor": -166,
            "total_delta_vs_detection_minor": -210,
            "buckets": {
                "odds_drift": -60, "rounding": -16, "fees_deductions": -50,
                "capped_reduced_stake": -40, "partial_execution": 0,
                "refund_void": 0, "settlement_variance": 0, "unexplained_variance": 0,
            },
        }],
        "items": [
            {
                "op_id": "op-settled-1", "origin": "scanner", "state": "closed", "status": "settled",
                "event_label": "Arsenal – Chelsea", "sport": "football", "market": "h2h",
                "created_us": NOW_US - 86400_000_000, "settled_us": NOW_US - 7200_000_000,
                "currency": "EUR", "scale": 2,
                "detection_profit_pct": "5.20", "detection_expected_profit_minor": 520,
                "plan_stake_minor": 10000, "plan_expected_profit_minor": 476, "plan_best_profit_minor": 490,
                "actual_stake_minor": 9200, "final_pnl_minor": 310,
                "delta_detection_to_plan_minor": -44, "delta_plan_to_actual_minor": -166,
                "buckets": {
                    "odds_drift": -60, "rounding": -16, "fees_deductions": -50,
                    "capped_reduced_stake": -40, "partial_execution": 0,
                    "refund_void": 0, "settlement_variance": 0, "unexplained_variance": 0,
                },
            },
            {
                "op_id": "op-open-99", "origin": "scanner", "state": "submission_unknown", "status": "unsettled",
                "event_label": "Slovan – Sparta", "sport": "football", "market": "h2h",
                "created_us": NOW_US - 1800_000_000, "settled_us": None,
                "currency": "EUR", "scale": 2,
                "detection_profit_pct": "4.10", "detection_expected_profit_minor": 410,
                "plan_stake_minor": 10000, "plan_expected_profit_minor": 395, "plan_best_profit_minor": 405,
                "actual_stake_minor": 5000, "final_pnl_minor": None,
                "delta_detection_to_plan_minor": -15, "delta_plan_to_actual_minor": None,
                "buckets": None,
            },
        ],
        "next_cursor": None,
    }

    report = {
        "timezone": "Europe/Bratislava", "period": "month",
        "from": "2026-12-01", "to": "2027-01-01",
        "incomplete": False, "as_of_seq": 42, "as_of_us": NOW_US,
        "totals_by_currency": [{
            "currency": "EUR", "scale": 2, "cash": 209000, "capital": 239000,
            "gross_turnover": 63000, "net_turnover": 63000, "settled_cost": 48000,
            "pnl": 310, "roi": "0.65", "accepted": 3, "rejected": 1,
        }],
        "buckets": [{
            "from": "2026-12-01", "to": "2027-01-01",
            "accounts": [{
                "account": "acc-fortuna-1", "book": "fortuna", "alias": "hlavny",
                "currency": "EUR", "scale": 2, "cash": 125000, "capital": 143000,
                "gross_turnover": 63000, "net_turnover": 63000, "settled_cost": 48000,
                "pnl": 310, "roi": "0.65", "accepted": 3, "rejected": 1,
                "rejected_volume_minor": 4500, "unknown_count": 1, "unknown_volume_minor": 5000,
                "avg_stake_minor": 21000, "fees_minor": 50, "net_deposits_minor": 0,
                "refunds_count": 0, "refunds_cost_minor": 0, "cancelled_count": 0,
                "cancelled_cost_minor": 0, "voids_count": 0, "voids_cost_minor": 0,
                "cashouts_count": 0, "cashout_gross_minor": 0,
            }],
        }],
    }

    rejected_ticket = {
        "id": "tk-rej-7", "op": "op-settled-1", "account": "acc-fortuna-1", "book": "fortuna",
        "submission": "rejected", "result": "none", "version": 2, "op_version": 5,
        "planned_minor": 4500, "planned_odds": "2.15",
        "attempted_minor": 4500, "declared_minor": 4500, "declared_odds": "2.15",
        "accepted_minor": None, "accepted_odds": None, "open_minor": 0, "pnl": 0, "pnl_minor": 0,
        "reject_reason": "Limit na trhu znížený na 20 EUR",
        "rejected_us": NOW_US - 3600_000_000,
        "decisions": [], "reviews": [],
    }

    op_settled = {
        "id": "op-settled-1", "state": "closed", "origin": "scanner", "version": 5,
        "created_us": NOW_US - 86400_000_000, "closed_us": NOW_US - 7200_000_000,
        "approved_plan": 1, "revoked": False, "continuation": None,
        "snapshot": {
            "home": "Arsenal", "away": "Chelsea", "sport": "football", "canonical_market": "h2h",
            "legs": [
                {"bookmaker": "FortunaSK", "event_name": "Arsenal – Chelsea", "market_name": "1X2", "selection_name": "1", "outcome": "home", "price": 2.1},
                {"bookmaker": "Tipos", "event_name": "Arsenal – Chelsea", "market_name": "1X2", "selection_name": "X2", "outcome": "away", "price": 2.0},
            ],
        },
        "plans": [], "tickets": [
            {"id": "tk-s-1", "ordinal": 0, "op": "op-settled-1", "account": "acc-fortuna-1", "submission": "accepted", "result": "won", "planned_minor": 4800, "planned_odds": "2.1", "accepted_minor": 4600, "accepted_odds": "2.08", "external_id": "FT-1001", "open_minor": 0, "hold_minor": 0, "pending_cost_minor": 0, "pnl": 4918, "decisions": [], "native": {"bookmaker": "FortunaSK"}},
            {"id": "tk-s-2", "ordinal": 1, "op": "op-settled-1", "account": "acc-tipos-1", "submission": "accepted", "result": "lost", "planned_minor": 5200, "planned_odds": "2.0", "accepted_minor": 4600, "accepted_odds": "2.0", "external_id": "TP-1002", "open_minor": 0, "hold_minor": 0, "pending_cost_minor": 0, "pnl": -4608, "decisions": [], "native": {"bookmaker": "Tipos"}},
        ],
        "reviews": [], "allowed_actions": [], "exposure": None,
    }

    op_unsettled = {
        "id": "op-open-99", "state": "submission_unknown", "origin": "scanner", "version": 3,
        "created_us": NOW_US - 1800_000_000, "closed_us": None,
        "approved_plan": 1, "revoked": True, "continuation": None,
        "snapshot": {
            "home": "Slovan", "away": "Sparta", "sport": "football", "canonical_market": "h2h",
            "legs": [
                {"bookmaker": "FortunaSK", "event_name": "Slovan – Sparta", "market_name": "1X2", "selection_name": "1", "outcome": "home", "price": 2.2},
                {"bookmaker": "Tipos", "event_name": "Slovan – Sparta", "market_name": "1X2", "selection_name": "X2", "outcome": "away", "price": 1.95},
            ],
        },
        "plans": [], "tickets": [
            {"id": "tk-unk-1", "ordinal": 0, "op": "op-open-99", "account": "acc-fortuna-1", "submission": "unknown", "result": "none", "planned_minor": 5000, "planned_odds": "2.2", "accepted_minor": None, "open_minor": 0, "hold_minor": 5000, "pending_cost_minor": 0, "pnl": 0, "decisions": [], "native": {"bookmaker": "FortunaSK"}},
            {"id": "tk-cred-2", "ordinal": 1, "op": "op-open-99", "account": "acc-tipos-1", "submission": "accepted", "result": "open", "planned_minor": 5000, "planned_odds": "1.95", "accepted_minor": 5000, "accepted_odds": "1.95", "external_id": "TP-2001", "open_minor": 5000, "hold_minor": 0, "pending_cost_minor": 0, "pnl": 0, "decisions": [], "native": {"bookmaker": "Tipos"}},
        ],
        "reviews": [
            {"id": "rev-op-1", "op": "op-open-99", "ticket": "tk-unk-1", "reason": "intent_expired", "opened_seq": 39, "opened_us": NOW_US - 1080_000_000, "age_seconds": 1080, "overdue": True, "resolved_seq": None},
        ],
        "allowed_actions": ["accept", "reject", "not_submitted"], "exposure": None,
    }

    audit_items = [
        {"seq": 42, "kind": "credit", "effective_us": NOW_US - 7200_000_000, "recorded_us": NOW_US - 7100_000_000,
         "actor": "owner", "account": "acc-fortuna-1", "op": "op-settled-1", "ticket": "tk-s-1",
         "data": {"cost_minor": 4600, "gross_minor": 9568, "fee_minor": 50, "decision_seq": 41},
         "evidence": {"type": "account_statement", "reference": "FT-1001", "at_us": NOW_US - 7200_000_000}},
        {"seq": 40, "kind": "reject", "effective_us": NOW_US - 3600_000_000, "recorded_us": NOW_US - 3590_000_000,
         "actor": "owner", "account": "acc-fortuna-1", "op": "op-settled-1", "ticket": "tk-rej-7",
         "data": {"reason": "Limit na trhu znížený na 20 EUR", "attempted_minor": 4500},
         "evidence": {"type": "operator_receipt", "reference": "FT-REJ-7", "at_us": NOW_US - 3600_000_000}},
    ]

    stmt_preview = {
        "preview_id": "prev-sha256-9f8e7d6c",
        "bookmaker": "fortuna", "account": "acc-fortuna-1",
        "currency": "EUR", "scale": 2, "filename": "fortuna_vypis.csv",
        "row_count": 4,
        "parse_warnings": ["Riadok 5: prázdny dátum vynechaný v metadátach"],
        "summary": {
            "exact_match": 1, "discrepancy": 1, "ambiguous": 1,
            "unmatched_statement": 0, "unmatched_ledger": 1, "balance_only_row": 1,
        },
        "rows": [
            {
                "row_id": "r-1", "row_number": 1, "classification": "exact_match", "row_kind": "bet",
                "confidence": "high", "match_rule": "external_ticket_id",
                "statement": {"ticket_id": "FT-1001", "stake_minor": 4600, "payout_minor": 9568, "odds": "2.08", "status": "won", "timestamp": "2026-12-15 10:00"},
                "ledger_match": {"ticket_id": "tk-s-1", "external_id": "FT-1001", "accepted_minor": 4600, "status": "won"},
                "candidates": [], "diffs": [], "manual_confirmation_required": False, "can_infer_acceptance": False, "note": "",
            },
            {
                "row_id": "r-2", "row_number": 2, "classification": "discrepancy", "row_kind": "bet",
                "confidence": "high", "match_rule": "external_ticket_id",
                "statement": {"ticket_id": "FT-1009", "stake_minor": 5000, "payout_minor": 9400, "odds": "1.90", "status": "won", "timestamp": "2026-12-15 11:00"},
                "ledger_match": {"ticket_id": "tk-diff-2", "external_id": "FT-1009", "accepted_minor": 5000, "status": "won"},
                "candidates": [],
                "diffs": [{"field": "payout_minor", "statement": 9400, "ledger": 9500}],
                "manual_confirmation_required": True, "can_infer_acceptance": False, "note": "Rozdiel výplaty o 1,00 EUR",
            },
            {
                "row_id": "r-3", "row_number": 3, "classification": "ambiguous", "row_kind": "bet",
                "confidence": "low", "match_rule": "stake_time_window",
                "statement": {"ticket_id": "FT-AMB-3", "stake_minor": 5000, "odds": "2.20", "status": "open", "timestamp": "2026-12-15 12:00"},
                "ledger_match": None,
                "candidates": [
                    {"ticket_id": "tk-unk-1", "external_id": None, "accepted_minor": 5000},
                    {"ticket_id": "tk-other-2", "external_id": None, "accepted_minor": 5000},
                ],
                "diffs": [], "manual_confirmation_required": True, "can_infer_acceptance": False,
                "note": "2 kandidátske tikety v rovnakom okne — vyžaduje ručný výber.",
            },
            {
                "row_id": "r-4", "row_number": 4, "classification": "balance_only_row", "row_kind": "balance",
                "confidence": "info", "match_rule": "balance_snapshot",
                "statement": {"balance_minor": 125000, "timestamp": "2026-12-15 13:00"},
                "ledger_match": None, "candidates": [], "diffs": [],
                "manual_confirmation_required": False, "can_infer_acceptance": False,
                "note": "Informačný riadok zostatku — nemožno odvodiť prijatie tiketu.",
            },
        ],
        "unmatched_ledger_tickets": [
            {"ticket_id": "tk-missing-9", "external_id": "FT-9999", "accepted_minor": 2500, "submission": "accepted", "result": "open", "accepted_us": NOW_US - 5000_000_000},
        ],
    }

    return {
        "overview": overview, "daily": daily, "readiness": readiness,
        "actions": actions, "bankroll": bankroll, "attribution": attribution,
        "report": report, "rejected_ticket": rejected_ticket,
        "ops": {"op-settled-1": op_settled, "op-open-99": op_unsettled},
        "audit": audit_items, "stmt_preview": stmt_preview,
    }


class BetTrackerProUiTest(unittest.TestCase):
    shots = os.environ.get("BT_PRO_SHOTS") or (
        sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else ""
    )

    @classmethod
    def setUpClass(cls):
        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch(
            executable_path=chromium_exe(cls._pw),
            headless=True,
            args=["--no-first-run", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"],
        )

    @classmethod
    def tearDownClass(cls):
        cls._browser.close()
        cls._pw.stop()

    def _mount(self, ctx, fixtures):
        page = ctx.new_page()
        page.set_default_timeout(7000)
        console_errors = []
        page_errors = []
        external = []
        calls = []

        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: page_errors.append(str(e)))

        def route(r):
            url = r.request.url
            method = r.request.method
            parsed = urlparse(url)
            if parsed.hostname != "127.0.0.1":
                external.append(url)
                return r.abort()
            if parsed.path == "/operator/bettracker/bettracker.js":
                return r.fulfill(status=200, content_type="text/javascript; charset=utf-8", body=JS)
            if parsed.path == "/operator/redesign/static/bettracker_eur_ledger.js":
                return r.fulfill(status=200, content_type="text/javascript; charset=utf-8", body=EUR_JS)
            if parsed.path == "/operator/bettracker/bettracker.css":
                return r.fulfill(status=200, content_type="text/css; charset=utf-8", body=CSS)
            if parsed.path == "/operator/bettracker/":
                return r.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    headers={"Content-Security-Policy": PRODUCTION_CSP, "Referrer-Policy": "no-referrer"},
                    body=HTML,
                )
            if parsed.path.startswith("/api/bettracker/v2/"):
                auth = r.request.headers.get("authorization", "")
                if auth != f"Bearer {KEY}":
                    return r.fulfill(status=403, content_type="application/json", body='{"error":"forbidden"}')
                res = parsed.path[len("/api/bettracker/v2/"):]
                qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                body_json = r.request.post_data_json if method == "POST" else None
                calls.append((method, res, qs, body_json))

                if res == "overview":
                    return r.fulfill(status=200, content_type="application/json", body=json.dumps(fixtures["overview"]))
                if res == "daily":
                    return r.fulfill(status=200, content_type="application/json", body=json.dumps(fixtures["daily"]))
                if res == "readiness":
                    return r.fulfill(status=200, content_type="application/json", body=json.dumps(fixtures["readiness"]))
                if res == "actions":
                    return r.fulfill(status=200, content_type="application/json", body=json.dumps(fixtures["actions"]))
                if res == "bankroll":
                    return r.fulfill(status=200, content_type="application/json", body=json.dumps(fixtures["bankroll"]))
                if res == "attribution":
                    items = fixtures["attribution"]["items"]
                    if qs.get("op"):
                        items = [x for x in items if x["op_id"] == qs["op"]]
                    payload = dict(fixtures["attribution"], items=items)
                    return r.fulfill(status=200, content_type="application/json", body=json.dumps(payload))
                if res == "report":
                    return r.fulfill(status=200, content_type="application/json", body=json.dumps(fixtures["report"]))
                if res == "operations":
                    if qs.get("id") in fixtures["ops"]:
                        return r.fulfill(status=200, content_type="application/json", body=json.dumps({"items": [fixtures["ops"][qs["id"]]], "as_of_seq": 42}))
                    return r.fulfill(status=200, content_type="application/json", body=json.dumps({"items": list(fixtures["ops"].values()), "as_of_seq": 42}))
                if res == "tickets":
                    items = [fixtures["rejected_ticket"]]
                    return r.fulfill(status=200, content_type="application/json", body=json.dumps({"items": items, "next_cursor": None, "as_of_seq": 42}))
                if res == "audit":
                    items = fixtures["audit"]
                    if qs.get("kind"):
                        items = [e for e in items if e["kind"] == qs["kind"]]
                    if qs.get("q"):
                        needle = qs["q"].lower()
                        items = [e for e in items if needle in json.dumps(e).lower()]
                    return r.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({"items": items, "total": len(items), "offset": int(qs.get("offset", 0)), "limit": int(qs.get("limit", 50)), "next_cursor": None, "as_of_seq": 42}),
                    )
                if res == "statements/preview" and method == "POST":
                    return r.fulfill(status=200, content_type="application/json", body=json.dumps(fixtures["stmt_preview"]))
                if res == "statements/confirm" and method == "POST":
                    sels = body_json.get("selections") or []
                    applied = {
                        "attached_external_ids": sum(1 for s in sels if s["action"] == "attach_external_id"),
                        "reviews_opened": sum(1 for s in sels if s["action"] == "flag_review"),
                        "acknowledged": sum(1 for s in sels if s["action"] == "acknowledge_match"),
                        "ignored": sum(1 for s in sels if s["action"] == "ignore"),
                    }
                    return r.fulfill(
                        status=200, content_type="application/json",
                        body=json.dumps({
                            "request_id": body_json["request_id"], "duplicate": False,
                            "preview_id": body_json["preview_id"], "applied": applied, "last_seq": 43,
                        }),
                    )
                return r.fulfill(status=404, content_type="application/json", body='{"error":"not_found"}')
            return r.abort()

        ctx.route("**/*", route)
        return page, console_errors, page_errors, external, calls

    def _assert_no_overflow(self, page, label):
        dims = page.evaluate("() => ({ sw: document.documentElement.scrollWidth, iw: window.innerWidth })")
        self.assertLessEqual(dims["sw"], dims["iw"], f"Horizontal overflow on {label}: {dims}")

    def test_all_six_features_desktop_and_mobile(self):
        fixtures = make_fixtures(backup_verified=True)
        for vp in VIEWPORTS:
            tag = f"{vp['width']}x{vp['height']}"
            with self.subTest(viewport=tag), self._browser.new_context(viewport=vp, service_workers="block") as ctx:
                page, console_errors, page_errors, external, calls = self._mount(ctx, fixtures)
                shot_dir = Path(self.shots) if self.shots else None
                if shot_dir:
                    shot_dir.mkdir(parents=True, exist_ok=True)

                def shot(name):
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / f"bettracker-pro-{tag}-{name}.png"), full_page=True)

                page.goto("http://127.0.0.1:8790/operator/bettracker/")
                # Before unlock: header backup metadata must stay hidden
                expect(page.locator("#backup-meta-badge")).to_be_hidden()

                page.locator("#key-input").fill(KEY)
                page.locator("#unlock-form button").click()
                expect(page.locator("#appshell")).to_be_visible()

                # 1. Header backup metadata indicator + Centrum pripravenosti
                expect(page.locator("#backup-meta-badge")).to_be_visible()
                expect(page.locator("#backup-meta-badge")).to_contain_text("Záloha: overená")
                expect(page.locator("#backup-meta-badge")).to_contain_text("seq 42")

                rd = page.locator("#readiness-center")
                expect(rd).to_be_visible()
                expect(rd).to_contain_text("Centrum pripravenosti")
                expect(rd).to_contain_text("MANUAL · záloha overená")
                expect(rd).to_contain_text("Automatické podávanie: VYPNUTÉ")
                expect(rd).to_contain_text("book-20261215-040000.db")
                expect(rd).to_contain_text("128.0 KiB")
                expect(rd).to_contain_text("a1b2c3d4e5f6")
                expect(rd).to_contain_text("Tipos")

                # 3. Action Center ("Najprv vyrieš toto") — zero auto-retry on uncertain bets
                ac = page.locator("#action-center")
                expect(ac).to_be_visible()
                expect(ac).to_contain_text("Najprv vyrieš toto")
                expect(ac).to_contain_text("Neisté podanie")
                expect(ac).to_contain_text("50,00")
                expect(ac).to_contain_text("18 min")
                expect(ac).to_contain_text("Bez automatického opakovania")
                expect(ac).to_contain_text("Čiastočné vyplnenie")
                expect(ac).to_contain_text("Vyhodnotené bez platby")
                expect(ac).to_contain_text("Zastaraný zostatok")
                # Strictly NO retry button inside Action Center
                ac_buttons = ac.locator("button, a").all_inner_texts()
                for txt in ac_buttons:
                    self.assertNotIn("retry", txt.lower())
                    self.assertNotIn("opakovať", txt.lower())

                self._assert_no_overflow(page, f"{tag}/overview")
                shot("overview")

                # 2. Bankroll & True Drawdown Control Panel
                page.locator('[data-view="bankroll"]').click()
                expect(page.locator('[data-bankroll-currency="EUR"]')).to_be_visible()
                expect(page.locator("#view")).to_contain_text("Skutočná strata a drawdown")
                expect(page.locator("#view")).to_contain_text("2 040,00")
                expect(page.locator("#view")).to_contain_text("300,00")
                expect(page.locator("#view")).to_contain_text("170,00")
                expect(page.locator("#view")).to_contain_text("45,00")
                expect(page.locator("#view")).to_contain_text("62,00")
                expect(page.locator("#view")).to_contain_text("14.25 %")
                expect(page.locator("#view")).to_contain_text("Slovan – Sparta")
                expect(page.locator("#view")).to_contain_text("Do 6 hodín")
                # Separated positive-profit gubbing panel
                gub = page.locator("#gubbing-risk-panel")
                expect(gub).to_be_visible()
                expect(gub).to_contain_text("Riziko limitu zisku / obmedzenia účtu (gubbing)")
                expect(gub).to_contain_text("Kladný zisk — nie strata bankrollu")
                self._assert_no_overflow(page, f"{tag}/bankroll")
                shot("bankroll")

                # 2b + 6. Accounts view: gubbing relabel, 1-52 weeks selector, open-review age badges
                page.locator('[data-view="accounts"]').click()
                expect(page.locator('[data-account-card="acc-fortuna-1"]')).to_contain_text("Riziko limitu zisku (gubbing)")
                expect(page.locator('[data-account-card="acc-fortuna-1"]')).to_contain_text("po termíne")
                weeks_opts = page.locator('select[id="rule-health_weeks-acc-fortuna-1"] option').count()
                self.assertEqual(weeks_opts, 52)
                self._assert_no_overflow(page, f"{tag}/accounts")

                # 4 + 6. Reports: Expected vs Realized P/L Attribution + 1-52 weeks + rejected drilldown
                page.locator('[data-view="report"]').click()
                rep_attr = page.locator("#report-attribution")
                expect(rep_attr).to_be_visible()
                expect(rep_attr).to_contain_text("5,20")
                expect(rep_attr).to_contain_text("4,76")
                expect(rep_attr).to_contain_text("3,10")
                expect(rep_attr).to_contain_text("Posun kurzu")
                expect(rep_attr).to_contain_text("Poplatky a zrážky")
                # Settled vs Unsettled attribution safety invariant
                expect(page.locator('tr[data-attr-op="op-settled-1"]')).to_contain_text("3,10")
                unsettled_row = page.locator('tr[data-attr-op="op-open-99"]')
                expect(unsettled_row).to_contain_text("nevyrovnané")
                self.assertNotIn("3,10", unsettled_row.inner_text())

                # Rejected-ticket drilldown button inside report bucket
                page.locator('details').filter(has_text='Kontá v tomto období').first.locator('summary').click()
                page.locator('[data-action="report-drill"][data-basis="rejected"]').first.click()
                expect(page.locator('[data-drill-slot]').first).to_contain_text("Limit na trhu znížený na 20 EUR")

                # 1-52 week review selector in Report filters
                page.locator("#r-period").select_option("week")
                expect(page.locator("#r-weeks")).to_be_enabled()
                self.assertEqual(page.locator("#r-weeks option").count(), 53)  # empty + 1..52
                page.locator("#r-weeks").select_option("12")
                page.locator("#report-filters button[type=submit]").click()
                expect(page.locator("#report-filters")).to_be_visible()
                report_qs = [q for m, res, q, _ in calls if res == "report"]
                self.assertTrue(any(q.get("period") == "week" and q.get("weeks") == "12" and "from" not in q for q in report_qs))
                self._assert_no_overflow(page, f"{tag}/report")
                shot("report-attribution")

                # 4b. Operation Detail attribution: unsettled MUST NEVER show final P/L
                page.locator('tr[data-attr-op="op-open-99"] a[data-open-op="op-open-99"]').click()
                op_attr = page.locator("#op-attribution")
                expect(op_attr).to_be_visible()
                expect(op_attr).to_contain_text("Nevyrovnané — konečný P/L sa nezobrazuje")
                expect(page.locator('section[data-review="rev-op-1"]')).to_contain_text("po termíne")
                self._assert_no_overflow(page, f"{tag}/op-unsettled")

                # Settled operation detail shows 8-bucket attribution
                page.locator('[data-view="report"]').click()
                page.locator('tr[data-attr-op="op-settled-1"] a[data-open-op="op-settled-1"]').click()
                expect(page.locator("#op-attribution")).to_contain_text("Vyrovnané")
                expect(page.locator("#op-attribution")).to_contain_text("+3,10")
                expect(page.locator("#op-attribution")).to_contain_text("Obmedzený / znížený vklad")
                self._assert_no_overflow(page, f"{tag}/op-settled")

                # 6b. Tickets view: rejected drilldown shortcut
                page.locator('[data-view="tickets"]').click()
                page.locator('[data-action="tickets-rejected"]').click()
                expect(page.locator("#view")).to_contain_text("odmietnuté (drilldown)")
                expect(page.locator("#view")).to_contain_text("Limit na trhu znížený na 20 EUR")
                self._assert_no_overflow(page, f"{tag}/tickets-rejected")

                # 5. Offline Statement CSV/XLSX Import & Reconciliation Preview + Confirm
                page.locator('[data-view="statements"]').click()
                expect(page.locator("#stmt-h")).to_be_visible()
                csv_bytes = "ticket_id;stake;payout;status\nFT-1001;46,00;95,68;won\n".encode("utf-8")
                page.locator("#stmt-file").set_input_files({
                    "name": "fortuna_vypis.csv",
                    "mimeType": "text/csv",
                    "buffer": csv_bytes,
                })
                page.locator("#stmt-preview-btn").click()
                prev_card = page.locator("#stmt-preview-card")
                expect(prev_card).to_be_visible()
                expect(prev_card).to_contain_text("prev-sha256-9f8e7d6c")
                expect(prev_card).to_contain_text("Presná zhoda")
                expect(prev_card).to_contain_text("Rozdiel polí")
                expect(prev_card).to_contain_text("payout_minor")
                expect(prev_card).to_contain_text("Nejednoznačné (ručný výber)")
                # Balance-only row MUST NOT offer acceptance confirmation
                bal_row = page.locator('tr[data-stmt-row="r-4"]')
                expect(bal_row).to_contain_text("Len informačné")
                expect(bal_row).to_contain_text("Zostatok nikdy nepotvrdzuje prijatie tiketu")
                self.assertEqual(bal_row.locator("select").count(), 0)
                # Ambiguous row defaults to ignore, requires explicit candidate if attaching
                self.assertEqual(page.locator('select[data-stmt-act="r-3"]').input_value(), "ignore")
                page.locator('select[data-stmt-act="r-3"]').select_option("attach_external_id")
                page.locator('select[data-stmt-cand="r-3"]').select_option("tk-unk-1")
                self._assert_no_overflow(page, f"{tag}/statements-preview")
                shot("statements")

                # Explicit confirm flow via BetTracker modal
                page.locator('[data-action="stmt-confirm"]').click()
                expect(page.locator("#confirm-overlay")).to_be_visible()
                expect(page.locator("#confirm-body")).to_contain_text("prev-sha256-9f8e7d6c")
                page.locator("#confirm-check").check()
                page.locator("#confirm-ok").click()
                expect(page.locator("#stmt-confirm-result")).to_be_visible()
                expect(page.locator("#stmt-confirm-result")).to_contain_text("Potvrdenie výpisu zapísané")
                confirm_posts = [b for m, res, _, b in calls if res == "statements/confirm" and m == "POST"]
                self.assertEqual(len(confirm_posts), 1)
                cbody = confirm_posts[0]
                self.assertTrue(cbody["confirmed"])
                self.assertEqual(cbody["currency"], "EUR")
                self.assertEqual(base64.b64decode(cbody["content_base64"]), csv_bytes)
                by_row = {s["row_id"]: s for s in cbody["selections"]}
                self.assertEqual(by_row["r-3"]["action"], "attach_external_id")
                self.assertEqual(by_row["r-3"]["ticket_id"], "tk-unk-1")
                self.assertEqual(by_row["r-4"]["action"], "ignore")
                self.assertIsNone(by_row["r-4"]["ticket_id"])

                # 6c. Server-side Audit filters
                page.locator('[data-view="audit"]').click()
                expect(page.locator("#audit-filters")).to_be_visible()
                page.locator("#a-book").select_option("fortuna")
                page.locator("#a-kind").fill("reject")
                page.locator("#a-q").fill("Limit")
                page.locator("#audit-filters button[type=submit]").click()
                expect(page.locator("#view")).to_contain_text("reject")
                audit_qs = [q for m, res, q, _ in calls if res == "audit"]
                self.assertTrue(any(q.get("book") == "fortuna" and q.get("kind") == "reject" and q.get("q") == "Limit" for q in audit_qs))
                self._assert_no_overflow(page, f"{tag}/audit")

                # Lock wipes ALL BetTracker Pro state & header metadata from DOM
                page.locator("#lock-btn").click()
                expect(page.locator("#lockscreen")).to_be_visible()
                expect(page.locator("#appshell")).to_be_hidden()
                expect(page.locator("#backup-meta-badge")).to_be_hidden()
                self.assertEqual(page.locator("#view").inner_html(), "")
                self.assertEqual(page.evaluate("() => [localStorage.length, sessionStorage.length]"), [0, 0])
                self.assertNotIn("fortuna_vypis.csv", page.content())
                self.assertNotIn("2 040,00", page.content())

                self.assertEqual(console_errors, [], f"Console errors on {tag}: {console_errors}")
                self.assertEqual(page_errors, [], f"Page errors on {tag}: {page_errors}")
                self.assertEqual(external, [], f"External requests on {tag}: {external}")

    def test_unverified_backup_safety_requirements_never_hidden(self):
        fixtures = make_fixtures(backup_verified=False)
        with self._browser.new_context(viewport=VIEWPORTS[0], service_workers="block") as ctx:
            page, console_errors, page_errors, external, _ = self._mount(ctx, fixtures)
            page.goto("http://127.0.0.1:8790/operator/bettracker/")
            page.locator("#key-input").fill(KEY)
            page.locator("#unlock-form button").click()
            expect(page.locator("#appshell")).to_be_visible()
            expect(page.locator("#backup-meta-badge")).to_contain_text("Záloha: chýba/neoverená")
            rd = page.locator("#readiness-center")
            expect(rd).to_contain_text("Nová expozícia blokovaná")
            expect(rd).to_contain_text("Nebola nájdená žiadna overená záloha.")
            expect(rd).to_contain_text("surebet-bettracker-backup")
            self.assertEqual((console_errors, page_errors, external), ([], [], []))


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]], verbosity=2)
