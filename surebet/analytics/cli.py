"""Runnable CLI entry point for ``surebet.analytics``.

Supports three input modes:
1. ``--proxmox-host proxmox2``: strictly read-only anonymized SSH extraction.
2. ``--arb-history-db PATH --pilot-state-db PATH``: local read-only SQLite (``mode=ro``).
3. ``--snapshot-json PATH``: offline reproducible run from a previously saved snapshot.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from surebet.analytics.bankroll import build_bankroll_report
from surebet.analytics.ev_simulator import (
    build_sim_params_for_direction,
    compute_pair_breakeven_table,
    sweep_roi_thresholds,
)
from surebet.analytics.leg_order import build_leg_ordering_matrix
from surebet.analytics.partial_accept import (
    build_standard_partial_accept_scenarios,
    verify_partial_accept_dominance,
)
from surebet.analytics.privacy import require_zero_pii_text
from surebet.analytics.report import generate_live_readiness_report
from surebet.analytics.schemas import TelemetrySnapshot
from surebet.analytics.telemetry import (
    extract_from_local_sqlite,
    extract_from_proxmox2,
    load_snapshot_json,
    save_snapshot_json,
)


def run_pipeline(
    snapshot: TelemetrySnapshot,
    *,
    seed: int = 20261223,
    mc_paths: int = 15_000,
    reference_roi_pct: float = 2.0,
    stake_eur: float = 10.0,
    target_daily_attempts: float = 20.0,
    p_cancel_base: float = 0.92,
    p_conditional_active: float = 0.90,
) -> dict[str, Any]:
    """Execute the full quantitative EV, leg-ordering, PARTIAL_ACCEPT, bankroll & report pipeline."""
    leg_order_matrix = build_leg_ordering_matrix(
        snapshot,
        reference_roi_pct=reference_roi_pct,
        stake_eur=stake_eur,
        p_cancel_base=p_cancel_base,
        p_conditional_active=p_conditional_active,
        n_paths=mc_paths,
        seed=seed,
    )
    ordered_pairs = [(d.recommended_leg1, d.recommended_leg2) for d in leg_order_matrix]

    cont_rows = compute_pair_breakeven_table(
        snapshot,
        stakes=(10.0, 15.0),
        p_cancel_base=p_cancel_base,
        p_conditional_active=p_conditional_active,
        reference_roi_pct=reference_roi_pct,
        ordered_pairs=ordered_pairs,
        use_whole_euro_alloc=False,
        n_paths=mc_paths,
        seed=seed,
    )
    disc_rows = compute_pair_breakeven_table(
        snapshot,
        stakes=(10.0,),
        p_cancel_base=p_cancel_base,
        p_conditional_active=p_conditional_active,
        reference_roi_pct=reference_roi_pct,
        ordered_pairs=ordered_pairs,
        use_whole_euro_alloc=True,
        n_paths=max(2_000, mc_paths // 2),
        seed=seed,
    )
    disc_by_pair = {str(r["pair_key"]): r for r in disc_rows}
    for row in cont_rows:
        d_row = disc_by_pair.get(str(row["pair_key"]))
        if d_row is not None and abs(float(row["stake_eur"]) - 10.0) < 1e-6:
            row["discrete_breakeven_roi_pct"] = d_row["breakeven_roi_pct"]
            row["discrete_whole_euro_drag_eur"] = d_row["whole_euro_drag_eur"]

    # Reference pair ROI x stake x cancel sweep (FortunaSK -> NikeSK baseline pilot pair)
    ref_pair_dec = next(
        (d for d in leg_order_matrix if d.pair == ("FortunaSK", "NikeSK")),
        leg_order_matrix[0],
    )
    ref_params_cont = build_sim_params_for_direction(
        ref_pair_dec.recommended_leg1,
        ref_pair_dec.recommended_leg2,
        snapshot,
        roi_pct=reference_roi_pct,
        stake_eur=stake_eur,
        p_cancel_base=p_cancel_base,
        p_conditional_active=p_conditional_active,
        use_whole_euro_alloc=False,
    )
    roi_sweep_points = sweep_roi_thresholds(
        ref_params_cont,
        roi_pcts=(0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0),
        stakes=(5.0, 10.0, 15.0),
        cancel_probs=(0.75, 0.85, 0.90, 0.95, 0.98),
        n_paths=max(2_000, mc_paths // 2),
        seed=seed,
    )
    disc_sweep_points = sweep_roi_thresholds(
        replace(ref_params_cont, use_whole_euro_alloc=True),
        roi_pcts=(0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0),
        stakes=(5.0, 10.0, 15.0),
        cancel_probs=(0.90,),
        n_paths=max(2_000, mc_paths // 2),
        seed=seed,
    )

    pa_policies = build_standard_partial_accept_scenarios(snapshot)
    pa_verifications = [
        verify_partial_accept_dominance(
            pol.params,
            n_paths=max(2_000, mc_paths // 2),
            seed=seed,
        )
        for pol in pa_policies
    ]

    pair_ev_map = {d.pair: d.recommended.ev_per_submitted_eur for d in leg_order_matrix}
    bankroll_report = build_bankroll_report(
        snapshot,
        pair_ev_map,
        target_daily_attempts=target_daily_attempts,
        avg_stake_eur=stake_eur,
        bankrolls=(500.0, 1000.0, 2000.0),
    )

    markdown = generate_live_readiness_report(
        snapshot,
        roi_sweep_points,
        cont_rows,
        leg_order_matrix,
        pa_verifications,
        bankroll_report,
        seed=seed,
        mc_paths=mc_paths,
        reference_roi_pct=reference_roi_pct,
        reference_stake_eur=stake_eur,
        reference_pair=(ref_pair_dec.recommended_leg1, ref_pair_dec.recommended_leg2),
        p_cancel_base=p_cancel_base,
        p_conditional_active=p_conditional_active,
        discrete_sweep_points=disc_sweep_points,
    )

    bundle = {
        "snapshot": snapshot.to_dict(),
        "seed": seed,
        "mc_paths": mc_paths,
        "reference_roi_pct": reference_roi_pct,
        "stake_eur": stake_eur,
        "pair_breakeven_rows": cont_rows,
        "roi_sweep_points": [p.to_dict() for p in roi_sweep_points],
        "discrete_sweep_points": [p.to_dict() for p in disc_sweep_points],
        "leg_order_matrix": [d.to_dict() for d in leg_order_matrix],
        "partial_accept_verifications": [v.to_dict() for v in pa_verifications],
        "bankroll_report": bankroll_report.to_dict(),
    }
    json_text = json.dumps(bundle, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
    require_zero_pii_text(json_text, context="analytics_bundle.json")

    return {
        "markdown": markdown,
        "bundle": bundle,
        "json_text": json_text,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m surebet.analytics",
        description="Quantitative EV, tail-risk, leg-ordering, PARTIAL_ACCEPT & bankroll engine (read-only).",
    )
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--proxmox-host", help="SSH host for strictly read-only anonymized extraction (e.g. proxmox2).")
    src.add_argument("--snapshot-json", type=Path, help="Path to a previously saved sanitized TelemetrySnapshot JSON.")
    src.add_argument("--arb-history-db", type=Path, help="Local arb_history.sqlite3 path (opened mode=ro).")

    parser.add_argument("--pilot-state-db", type=Path, help="Local pilot_state.sqlite3 path (required with --arb-history-db).")
    parser.add_argument("--seen-jsonl", type=Path, default=None, help="Optional local surebets_seen.jsonl path.")
    parser.add_argument("--save-snapshot", type=Path, default=None, help="Optional path to save sanitized TelemetrySnapshot JSON.")
    parser.add_argument("--output-report", type=Path, default=None, help="Write Markdown live-readiness report to this path.")
    parser.add_argument("--output-json", type=Path, default=None, help="Write full sanitized JSON analytics bundle to this path.")
    parser.add_argument("--seed", type=int, default=20261223, help="Deterministic RNG seed (default: 20261223).")
    parser.add_argument("--mc-paths", type=int, default=15_000, help="Monte Carlo paths per simulation (default: 15000).")
    parser.add_argument("--reference-roi-pct", type=float, default=2.0, help="Reference ROI%% for pair ranking (default: 2.0).")
    parser.add_argument("--stake-eur", type=float, default=10.0, help="Reference stake in EUR (default: 10.0).")
    parser.add_argument("--target-daily-attempts", type=float, default=20.0, help="Target daily execution volume for bankroll model (default: 20.0).")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.proxmox_host:
        snapshot = extract_from_proxmox2(args.proxmox_host)
    elif args.snapshot_json is not None:
        snapshot = load_snapshot_json(args.snapshot_json)
    else:
        if args.pilot_state_db is None:
            parser.error("--pilot-state-db is required when using --arb-history-db")
        snapshot = extract_from_local_sqlite(
            args.arb_history_db,
            args.pilot_state_db,
            seen_jsonl=args.seen_jsonl,
        )

    if args.save_snapshot is not None:
        save_snapshot_json(snapshot, args.save_snapshot)

    result = run_pipeline(
        snapshot,
        seed=args.seed,
        mc_paths=args.mc_paths,
        reference_roi_pct=args.reference_roi_pct,
        stake_eur=args.stake_eur,
        target_daily_attempts=args.target_daily_attempts,
    )

    if args.output_report is not None:
        args.output_report.parent.mkdir(parents=True, exist_ok=True)
        args.output_report.write_text(result["markdown"], encoding="utf-8")
    else:
        sys.stdout.write(result["markdown"])

    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(result["json_text"], encoding="utf-8")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
