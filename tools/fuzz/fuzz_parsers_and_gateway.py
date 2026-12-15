#!/usr/bin/env python3
"""Unified deterministic offline Python fuzz runner for surebet-scanner.

Orchestrates:
  1. Bookmaker parser fuzzer (`tools/fuzz/fuzz_bookmakers.py:run_bookmaker_fuzz`) when present
     (>= 18,000 adversarial cases in default mode).
  2. Gateway / OddsStore / Ingestion fuzzer (`tools/fuzz/fuzz_gateway.py:run_gateway_fuzz`)
     (>= 8,400 adversarial cases in default mode).

Combined default run executes >= 25,000 deterministic offline adversarial cases;
`--fast` runs a CI-friendly subset in < 10s. Exits non-zero on any failure.
"""
from __future__ import annotations

import argparse
import importlib
import json
import sys
import time
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.fuzz.fuzz_gateway import DEFAULT_ITERATIONS as GATEWAY_DEFAULT_ITERS
from tools.fuzz.fuzz_gateway import run_gateway_fuzz

BOOKMAKER_WEIGHT_NUM = 18_000
GATEWAY_WEIGHT_NUM = GATEWAY_DEFAULT_ITERS


def _load_bookmaker_fuzzer():
    """Import `run_bookmaker_fuzz` from `tools.fuzz.fuzz_bookmakers` if present."""
    bm_path = Path(__file__).resolve().with_name("fuzz_bookmakers.py")
    if not bm_path.is_file():
        return None
    mod = importlib.import_module("tools.fuzz.fuzz_bookmakers")
    fn = getattr(mod, "run_bookmaker_fuzz", None)
    if not callable(fn):
        raise RuntimeError("tools/fuzz/fuzz_bookmakers.py does not expose callable run_bookmaker_fuzz")
    return fn


def _normalize_suite_result(name: str, raw: dict[str, Any]) -> dict[str, Any]:
    total = int(raw.get("total", 0))
    passed = int(raw.get("passed", 0))
    failures = list(raw.get("failures") or ())
    failed = int(raw.get("failed", len(failures)))
    if failed == 0 and total > passed:
        failed = total - passed
    by_target_raw = raw.get("by_target") or {}
    by_target: dict[str, dict[str, int]] = {}
    for k, v in by_target_raw.items():
        if isinstance(v, dict):
            t_tot = int(v.get("total", 0))
            t_pas = int(v.get("passed", 0))
            t_fail = int(v.get("failed", max(0, t_tot - t_pas)))
            by_target[str(k)] = {"total": t_tot, "passed": t_pas, "failed": t_fail}
    return {
        "suite": name,
        "total": total,
        "passed": passed,
        "failed": failed,
        "failures": failures,
        "by_target": by_target,
        "seed": raw.get("seed"),
        "fast": bool(raw.get("fast", False)),
        "duration_sec": float(raw.get("duration_sec", 0.0)),
    }


def run_unified_fuzz(
    seed: int = 1337,
    iterations: int | None = None,
    fast: bool = False,
    gateway_only: bool = False,
) -> dict[str, Any]:
    """Run bookmaker (when available and enabled) + gateway fuzz suites deterministically."""
    t0 = time.monotonic()
    bm_fn = None if gateway_only else _load_bookmaker_fuzzer()

    bm_iters: int | None = None
    gw_iters: int | None = None
    if iterations is not None:
        if bm_fn is None:
            gw_iters = max(1, int(iterations))
        else:
            total_w = BOOKMAKER_WEIGHT_NUM + GATEWAY_WEIGHT_NUM
            bm_iters = max(1, (int(iterations) * BOOKMAKER_WEIGHT_NUM) // total_w)
            gw_iters = max(1, int(iterations) - bm_iters)

    suites: dict[str, dict[str, Any]] = {}
    all_failures: list[dict[str, Any]] = []
    combined_targets: dict[str, dict[str, int]] = {}
    total = 0
    passed = 0
    failed = 0

    if bm_fn is not None:
        bm_raw = bm_fn(seed=seed, iterations=bm_iters, fast=fast)
        bm_norm = _normalize_suite_result("bookmakers", bm_raw)
        suites["bookmakers"] = bm_norm
        total += bm_norm["total"]
        passed += bm_norm["passed"]
        failed += bm_norm["failed"]
        all_failures.extend(bm_norm["failures"])
        for tname, stats in bm_norm["by_target"].items():
            combined_targets[f"bookmaker:{tname}"] = stats

    gw_raw = run_gateway_fuzz(seed=seed, iterations=gw_iters, fast=fast)
    gw_norm = _normalize_suite_result("gateway", gw_raw)
    suites["gateway"] = gw_norm
    total += gw_norm["total"]
    passed += gw_norm["passed"]
    failed += gw_norm["failed"]
    all_failures.extend(gw_norm["failures"])
    for tname, stats in gw_norm["by_target"].items():
        combined_targets[f"gateway:{tname}"] = stats

    duration = round(time.monotonic() - t0, 3)
    return {
        "total": total,
        "passed": passed,
        "failed": failed,
        "failures": all_failures,
        "by_target": combined_targets,
        "suites": suites,
        "bookmakers_loaded": bm_fn is not None,
        "gateway_only": gateway_only,
        "seed": seed,
        "fast": fast,
        "duration_sec": duration,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Unified deterministic offline Python fuzz runner (Bookmakers + Gateway/OddsStore/Ingestion)"
    )
    ap.add_argument("--seed", type=int, default=1337, help="Deterministic PRNG seed (default: 1337)")
    ap.add_argument("--iterations", type=int, default=None, help="Optional total iteration override across active suites")
    ap.add_argument("--fast", action="store_true", help="Fast CI mode (<10s)")
    ap.add_argument("--json-out", type=str, default=None, help="Optional path to write JSON summary report")
    ap.add_argument("--gateway-only", action="store_true", help="Run only the Gateway/OddsStore/Ingestion suite")
    args = ap.parse_args(argv)

    res = run_unified_fuzz(
        seed=args.seed,
        iterations=args.iterations,
        fast=args.fast,
        gateway_only=args.gateway_only,
    )

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")

    mode_str = "gateway-only" if args.gateway_only else (
        "bookmakers+gateway" if res["bookmakers_loaded"] else "gateway (fuzz_bookmakers.py not present)"
    )
    print(
        f"fuzz_parsers_and_gateway [{mode_str}]: total={res['total']} passed={res['passed']} "
        f"failed={res['failed']} seed={res['seed']} fast={res['fast']} duration={res['duration_sec']:.2f}s"
    )
    for sname, sdata in res["suites"].items():
        print(
            f"  [suite:{sname}] total={sdata['total']} passed={sdata['passed']} "
            f"failed={sdata['failed']} duration={sdata['duration_sec']:.2f}s"
        )
        for tname, stats in sdata["by_target"].items():
            print(f"    - {tname:28s}: total={stats['total']:5d} passed={stats['passed']:5d} failed={stats['failed']:4d}")

    if res["failed"] > 0 or res["failures"]:
        print(f"\nFirst {min(20, len(res['failures']))} failures:")
        for fail in res["failures"][:20]:
            print(f"  {fail}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
