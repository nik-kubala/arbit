#!/usr/bin/env python3
"""Unified runner for all formal adversarial verifiers.

Executes:
  1. formal/verify/verify_arb_partition.py      (Domain 1: Arbitrage Partition & Settlement)
  2. formal/verify/verify_whole_euro_alloc.py   (Domains 2 & 3: Allocation, Rounding, Minimax & Exposure)
  3. formal/verify/verify_ledger_invariants.py  (Domain 4: BetTracker Financial Ledger Invariants)

Prints a combined summary of total checks and divergences, and exits non-zero
if any verifier fails or reports any divergence.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
VERIFY_DIR = Path(__file__).resolve().parent


@dataclass
class SuiteResult:
    name: str
    script: str
    returncode: int
    checks: int
    divergences: int
    detail: str
    elapsed_s: float
    parse_error: str | None = None

    @property
    def passed(self) -> bool:
        return (
            self.returncode == 0
            and self.divergences == 0
            and self.checks > 0
            and self.parse_error is None
        )


def _safe_env() -> dict[str, str]:
    """Ensure TMPDIR resolves symlinks (e.g. macOS /var -> /private/var) for BetTracker guards."""
    env = os.environ.copy()
    raw_tmp = env.get("TMPDIR") or tempfile.gettempdir()
    real_tmp = os.path.realpath(raw_tmp)
    if real_tmp != raw_tmp or "TMPDIR" not in env:
        env["TMPDIR"] = real_tmp
    return env


def _parse_arb_partition(stdout: str) -> tuple[int, int, str, str | None]:
    m_tot = re.search(r"^\s*TOTAL\s*:\s*([0-9,]+)\s+checks\b", stdout, re.MULTILINE)
    m_div = re.search(r"^\s*Divergences found\s*:\s*([0-9,]+)\b", stdout, re.MULTILINE)
    if not m_tot or not m_div:
        return 0, -1, "", "failed to parse verify_arb_partition.py summary"
    checks = int(m_tot.group(1).replace(",", ""))
    divs = int(m_div.group(1).replace(",", ""))
    return checks, divs, f"{checks:,d} checks", None


def _parse_whole_euro_alloc(stdout: str) -> tuple[int, int, str, str | None]:
    m = re.search(
        r"TOTAL CASES:\s*([0-9,]+)\s+TOTAL DIVERGENCES:\s*([0-9,]+)",
        stdout,
    )
    if not m:
        return 0, -1, "", "failed to parse verify_whole_euro_alloc.py summary"
    cases = int(m.group(1).replace(",", ""))
    divs = int(m.group(2).replace(",", ""))
    return cases, divs, f"{cases:,d} cases", None


def _parse_ledger_invariants(stdout: str) -> tuple[int, int, str, str | None]:
    # Extract the trailing JSON object from stdout.
    start = stdout.find("{")
    end = stdout.rfind("}")
    if start < 0 or end <= start:
        return 0, -1, "", "failed to locate JSON summary in verify_ledger_invariants.py output"
    try:
        data = json.loads(stdout[start : end + 1])
    except json.JSONDecodeError as exc:
        return 0, -1, "", f"failed to parse ledger JSON summary: {exc}"
    checks = int(data.get("total_invariant_checks", 0))
    seqs = int(data.get("total_sequences", 0))
    trans = int(data.get("total_transitions", 0))
    divs = len(data.get("divergences", []))
    status = str(data.get("status", ""))
    if status != "PASS" and divs == 0:
        return checks, -1, "", f"unexpected ledger status={status!r}"
    detail = f"{checks:,d} invariant checks ({seqs:,d} sequences, {trans:,d} transitions)"
    return checks, divs, detail, None


SUITES = [
    ("Domain 1: ArbPartition & Settlement", "verify_arb_partition.py", _parse_arb_partition),
    ("Domains 2 & 3: WholeEuroAlloc & Minimax", "verify_whole_euro_alloc.py", _parse_whole_euro_alloc),
    ("Domain 4: LedgerInvariants", "verify_ledger_invariants.py", _parse_ledger_invariants),
]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run all formal adversarial verification suites.")
    parser.add_argument("-q", "--quiet", action="store_true", help="Print only the combined summary.")
    args = parser.parse_args(argv)

    env = _safe_env()
    results: list[SuiteResult] = []
    t_total = time.monotonic()

    for label, script_name, parse_fn in SUITES:
        script_path = VERIFY_DIR / script_name
        t0 = time.monotonic()
        proc = subprocess.run(
            [sys.executable, str(script_path)],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
        )
        dt = time.monotonic() - t0
        if not args.quiet:
            print(f"\n>>> Running {script_name} ({label}) ...")
            if proc.stdout:
                print(proc.stdout.rstrip())
            if proc.stderr:
                print(proc.stderr.rstrip(), file=sys.stderr)
        checks, divs, detail, parse_err = parse_fn(proc.stdout)
        results.append(
            SuiteResult(
                name=label,
                script=script_name,
                returncode=proc.returncode,
                checks=checks,
                divergences=divs,
                detail=detail,
                elapsed_s=dt,
                parse_error=parse_err,
            )
        )

    total_dt = time.monotonic() - t_total
    total_checks = sum(r.checks for r in results)
    total_divs = sum(max(0, r.divergences) for r in results)
    all_ok = all(r.passed for r in results)

    print("\n" + "=" * 86)
    print("UNIFIED FORMAL ADVERSARIAL VERIFICATION SUMMARY")
    print("=" * 86)
    for r in results:
        status = "PASS" if r.passed else "FAIL"
        div_str = str(r.divergences) if r.divergences >= 0 else "ERR"
        info = r.parse_error if r.parse_error else r.detail
        print(
            f"  [{status:4s}] {r.script:30s} | rc={r.returncode} | div={div_str:>3s} | {r.elapsed_s:5.2f}s | {info}"
        )
    print("-" * 86)
    print(
        f"  OVERALL: {'PASS' if all_ok else 'FAIL'}  |  "
        f"TOTAL CHECKS/CASES: {total_checks:,d}  |  "
        f"TOTAL DIVERGENCES: {total_divs}  |  "
        f"ELAPSED: {total_dt:.2f}s"
    )
    print("=" * 86)
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
