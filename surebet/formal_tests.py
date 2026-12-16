"""Formal verification CI gate and unittest integration.

Provides two unweakened verification layers:
  1. Static Lean 4 proof-integrity & harness gate (`run_static` / `FormalLeanStaticTests`):
     - Verifies `formal/lean/` toolchain pin, Lake roots, 0 external imports (`Init` only),
       0 `sorry`/`admit`/custom `axiom`/`native_decide`/non-`Init` tactics, and 100% 1-to-1
       `#print axioms` coverage across all 6 Lean 4 modules (`ArbPartition`,
       `WholeEuroAlloc`, `LedgerInvariants`, `SubsetIdentity`, `ExecutionStateMachine`,
       `ArbPartitionR19`).
     - Includes negative self-tests proving the static gate rejects injected `sorry`,
       custom `axiom`, `native_decide`, external `import`, missing `#print axioms`,
       and multiline-wrapped disallowed axioms.
     - Runs in ~0.1s with zero network or Lean binary requirement; executed unconditionally
       by `python -m surebet.tests`.

  2. Full adversarial exact-rational, identity, state-machine & ledger verifier gate
     (`run_adversarial` / `FormalAdversarialGateTests`):
     - Executes `formal/verify/run_all.py` unmodified and unweakened across all 6 suites.
     - Enforces exit code 0, `OVERALL: PASS`, `TOTAL DIVERGENCES: 0`, and per-suite
       minimum check counts. NEVER weakens or skips assertions.
     - Executed unconditionally alongside `run_static` by `python -m surebet.tests`.

CLI usage:
  python3 -m surebet.formal_tests                # static Lean audit + full adversarial gate
  python3 -m surebet.formal_tests --static-only  # fast (~0.1s) static Lean & harness gate
  python3 -m surebet.formal_tests --lake         # also require `cd formal/lean && lake build`
  python3 -m unittest surebet.formal_tests       # standard unittest runner (both test classes)
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
FORMAL_DIR = REPO_ROOT / "formal"
VERIFY_DIR = FORMAL_DIR / "verify"
RUN_ALL_SCRIPT = VERIFY_DIR / "run_all.py"
STATIC_AUDIT_SCRIPT = VERIFY_DIR / "check_lean_static.py"

EXPECTED_ROOTS = [
    "ArbPartition",
    "WholeEuroAlloc",
    "LedgerInvariants",
    "SubsetIdentity",
    "ExecutionStateMachine",
    "ArbPartitionR19",
]
MIN_PUBLIC_THEOREMS = 295

MIN_SUITE_CHECKS = {
    "verify_arb_partition.py": 103_497,
    "verify_whole_euro_alloc.py": 51_480,
    "verify_ledger_invariants.py": 4_873,
    "verify_subset_identity.py": 2_662,
    "verify_execution_state_machine.py": 4_865,
    "verify_arb_partition_r19.py": 17_043,
}
MIN_TOTAL_CHECKS = sum(MIN_SUITE_CHECKS.values())


def _load_static_module():
    spec = importlib.util.spec_from_file_location("formal_check_lean_static", STATIC_AUDIT_SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {STATIC_AUDIT_SCRIPT}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _parse_run_all_summary(stdout: str) -> tuple[str, int, int, dict[str, tuple[str, int, int, int]]]:
    """Parse the unified summary printed by `formal/verify/run_all.py`."""
    suites: dict[str, tuple[str, int, int, int]] = {}
    suite_re = re.compile(
        r"^\s*\[(PASS|FAIL)\]\s+(\S+\.py)\s+\|\s+rc=(-?\d+)\s+\|\s+div=\s*([0-9]+|ERR)\s+\|"
        r"\s+[0-9.]+s\s+\|\s+([0-9,]+)\s+(?:checks|cases|invariant checks)",
        re.MULTILINE,
    )
    for m in suite_re.finditer(stdout):
        status = m.group(1)
        script = m.group(2)
        rc = int(m.group(3))
        divs = -1 if m.group(4) == "ERR" else int(m.group(4))
        checks = int(m.group(5).replace(",", ""))
        suites[script] = (status, rc, divs, checks)

    m_overall = re.search(
        r"OVERALL:\s+(PASS|FAIL)\s+\|\s+TOTAL CHECKS/CASES:\s+([0-9,]+)\s+\|\s+TOTAL DIVERGENCES:\s+([0-9,]+)",
        stdout,
    )
    if not m_overall:
        raise AssertionError(
            "formal/verify/run_all.py did not emit expected OVERALL summary.\n"
            f"stdout tail:\n{stdout[-2000:]}"
        )
    overall = m_overall.group(1)
    total_checks = int(m_overall.group(2).replace(",", ""))
    total_divs = int(m_overall.group(3).replace(",", ""))
    return overall, total_checks, total_divs, suites


def _self_test_static_auditor(static_mod) -> None:
    """Negative self-tests proving the static Lean gate rejects proof-cheating patterns."""
    base_lean = (
        "namespace Demo\n"
        "theorem ok : True := trivial\n"
        "#print axioms ok\n"
        "end Demo\n"
    )
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "Demo.lean"
        p.write_text(base_lean, encoding="utf-8")
        clean = static_mod.audit_lean_module(p)
        assert not clean.lex_errors and not clean.imports and not clean.forbidden_hits, clean
        assert clean.public_theorems == ["Demo.ok"] and clean.printed_axioms == ["Demo.ok"], clean
        assert not clean.missing_axioms and not clean.extra_axioms, clean

        # Comments mentioning `sorry` must NOT trigger false positives, real proof-cheating MUST fail.
        p.write_text("-- 0 sorry in proof\n" + base_lean, encoding="utf-8")
        c_mod = static_mod.audit_lean_module(p)
        assert not c_mod.lex_errors and not c_mod.forbidden_hits

        for bad_name, snippet in (
            ("sorry", "namespace Demo\ntheorem ok : True := by sorry\n#print axioms ok\nend Demo\n"),
            ("sorryAx", "namespace Demo\ntheorem boom : False := sorryAx False false\n#print axioms boom\nend Demo\n"),
            ("admit", "namespace Demo\ntheorem ok : True := by admit\n#print axioms ok\nend Demo\n"),
            ("axiom", "namespace Demo\naxiom cheat : False\ntheorem ok : True := trivial\n#print axioms ok\nend Demo\n"),
            ("lcProof", "namespace Demo\ntheorem boom : False := lcProof\n#print axioms boom\nend Demo\n"),
            ("ofReduceBool", "namespace Demo\ntheorem boom : True := Lean.ofReduceBool\n#print axioms boom\nend Demo\n"),
            ("trustCompiler", "namespace Demo\ntheorem boom : True := Lean.trustCompiler\n#print axioms boom\nend Demo\n"),
            ("native_decide", "namespace Demo\ntheorem ok : 1 = 1 := by native_decide\n#print axioms ok\nend Demo\n"),
            ("rcases", "namespace Demo\ntheorem ok (h : True ∧ True) : True := by rcases h with ⟨a, _⟩; exact a\n#print axioms ok\nend Demo\n"),
        ):
            p.write_text(snippet, encoding="utf-8")
            bad = static_mod.audit_lean_module(p)
            assert bad.forbidden_hits, f"static auditor failed to reject {bad_name}"

        # Unbalanced block comments and unterminated strings MUST fail lexing (cannot hide `sorry`).
        for lex_name, snippet in (
            ("unclosed_block_comment", base_lean + "/-\ntheorem hidden : False := by sorry\n"),
            ("stray_close_comment", base_lean + "-/\n"),
            ("unterminated_string", base_lean + 'def s : String := "unterminated\n'),
        ):
            p.write_text(snippet, encoding="utf-8")
            bad_lex = static_mod.audit_lean_module(p)
            assert bad_lex.lex_errors, f"static auditor failed to reject {lex_name}"

        p.write_text("import Mathlib\n" + base_lean, encoding="utf-8")
        assert static_mod.audit_lean_module(p).imports, "static auditor failed to reject external import"

        p.write_text("namespace Demo\ntheorem ok : True := trivial\nend Demo\n", encoding="utf-8")
        assert static_mod.audit_lean_module(p).missing_axioms == ["Demo.ok"], "static auditor missed #print axioms gap"

    # Verify Lake `#print axioms` output validator rejects warm-cache no-ops and disallowed axioms,
    # handles Lean 4.14.0 multiline wrapping (including whitespace inside `depends on axioms:`),
    # and enforces zero Lean/Lake compiler warnings.
    expected = {"Demo.a", "Demo.b", "Demo.c", "Demo.d"}
    good_out = (
        "'Demo.a' does not depend on any axioms\n"
        "info: Demo.lean:12:0: 'Demo.b' depends on axioms: [propext,\n"
        " Classical.choice,\n"
        " Quot.sound]\n"
        "info: ./Demo.lean:13:0: 'Demo.c'\n"
        "  depends\n"
        "  on\n"
        "  axioms:\n"
        "  [propext,\n"
        "   Quot.sound]\n"
        "Demo.lean:14:0: info: 'Demo.d' does\n"
        "  not depend on any axioms\n"
    )
    assert static_mod.verify_lake_axiom_output(good_out, expected) == []
    assert static_mod.verify_lake_axiom_output("", expected), "empty warm-cache output must fail"
    assert static_mod.verify_lake_axiom_output(
        "'Demo.a' does not depend on any axioms\n", expected
    ), "partial theorem coverage must fail"
    for bad_out in (
        "'Demo.a' depends on axioms: [propext, sorryAx]\n'Demo.b' does not depend on any axioms\n'Demo.c' does not depend on any axioms\n'Demo.d' does not depend on any axioms\n",
        "'Demo.a' depends\n  on axioms: [propext,\n sorryAx]\n'Demo.b' does not depend on any axioms\n'Demo.c' does not depend on any axioms\n'Demo.d' does not depend on any axioms\n",
        "'Demo.a' depends on axioms: [Lean.ofReduceBool]\n'Demo.b' does not depend on any axioms\n'Demo.c' does not depend on any axioms\n'Demo.d' does not depend on any axioms\n",
        "'Demo.a' depends on axioms: [Lean.trustCompiler]\n'Demo.b' does not depend on any axioms\n'Demo.c' does not depend on any axioms\n'Demo.d' does not depend on any axioms\n",
        "'Demo.a' depends\n  on axioms: [propext,\n CustomAxiom,\n Quot.sound]\n'Demo.b' does not depend on any axioms\n'Demo.c' does not depend on any axioms\n'Demo.d' does not depend on any axioms\n",
    ):
        assert static_mod.verify_lake_axiom_output(bad_out, expected), f"must reject: {bad_out}"

    # Verify Lean/Lake warning gate rejects both `lake build` and `lake env lean` warning formats.
    assert static_mod.verify_no_lean_warnings(good_out + "Build completed successfully.\n") == []
    for warn_out in (
        "warning: ././LedgerInvariants.lean:643:5: unused variable `hs0`\n",
        "LedgerInvariants.lean:643:5: warning: unused variable `hs0`\n",
        "warning: lake configuration notice\n",
    ):
        assert static_mod.verify_no_lean_warnings(warn_out), f"must reject warning: {warn_out}"


def run_static(*, run_lake: bool = False) -> object:
    """Run the fast static Lean 4 proof-integrity and formal harness audit."""
    assert FORMAL_DIR.is_dir(), f"missing formal/ directory at {FORMAL_DIR}"
    assert RUN_ALL_SCRIPT.is_file(), f"missing {RUN_ALL_SCRIPT}"
    static_mod = _load_static_module()
    _self_test_static_auditor(static_mod)
    rep = static_mod.audit_formal(formal_dir=FORMAL_DIR, run_lake=run_lake)
    assert rep.passed, "Lean 4 static audit failed:\n  " + "\n  ".join(rep.errors)
    assert rep.total_public_theorems >= MIN_PUBLIC_THEOREMS, (
        rep.total_public_theorems,
        MIN_PUBLIC_THEOREMS,
    )
    assert rep.total_printed_axioms == rep.total_public_theorems, (
        rep.total_printed_axioms,
        rep.total_public_theorems,
    )
    return rep


def run_adversarial(*, quiet: bool = False) -> tuple[int, float, dict[str, tuple[str, int, int, int]]]:
    """Run `formal/verify/run_all.py` unweakened and assert 0 divergences across all 6 suites."""
    assert RUN_ALL_SCRIPT.is_file(), f"missing {RUN_ALL_SCRIPT}"
    cmd = [sys.executable, str(RUN_ALL_SCRIPT)]
    if quiet:
        cmd.append("--quiet")
    t0 = time.monotonic()
    proc = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    elapsed = time.monotonic() - t0
    if proc.returncode != 0:
        detail = (proc.stdout or "") + ("\n--- stderr ---\n" + proc.stderr if proc.stderr else "")
        raise AssertionError(
            f"formal/verify/run_all.py failed (rc={proc.returncode}, elapsed={elapsed:.2f}s):\n"
            f"{detail[-4000:]}"
        )
    if not quiet and proc.stdout:
        print(proc.stdout.rstrip())
    overall, total_checks, total_divs, suites = _parse_run_all_summary(proc.stdout)
    assert overall == "PASS", (overall, proc.stdout[-1500:])
    assert total_divs == 0, (total_divs, proc.stdout[-1500:])
    assert total_checks >= MIN_TOTAL_CHECKS, (total_checks, MIN_TOTAL_CHECKS)
    for script, min_cnt in MIN_SUITE_CHECKS.items():
        assert script in suites, f"missing suite {script} in run_all.py summary"
        st, rc, divs, cnt = suites[script]
        assert st == "PASS" and rc == 0 and divs == 0 and cnt >= min_cnt, (script, suites[script], min_cnt)
    return total_checks, elapsed, suites


class FormalLeanStaticTests(unittest.TestCase):
    """Fast (~0.1s) Lean 4 static proof-integrity and formal harness tests."""

    def test_lean_zero_sorry_axioms_and_harness(self) -> None:
        rep = run_static(run_lake=False)
        self.assertGreaterEqual(rep.total_public_theorems, MIN_PUBLIC_THEOREMS)
        self.assertEqual(rep.total_printed_axioms, rep.total_public_theorems)
        self.assertEqual(rep.roots, EXPECTED_ROOTS)

    def test_run_all_summary_parser_contract(self) -> None:
        sample = (
            "  [PASS] verify_arb_partition.py            | rc=0 | div=  0 |  2.07s | 103,497 checks\n"
            "  [PASS] verify_whole_euro_alloc.py         | rc=0 | div=  0 |  6.74s | 51,480 cases\n"
            "  [PASS] verify_ledger_invariants.py        | rc=0 | div=  0 |  6.50s | 4,873 invariant checks "
            "(174 sequences, 4,375 transitions)\n"
            "  [PASS] verify_subset_identity.py          | rc=0 | div=  0 |  1.20s | 2,662 invariant checks "
            "(660 cases)\n"
            "  [PASS] verify_execution_state_machine.py  | rc=0 | div=  0 |  9.80s | 4,865 invariant checks "
            "(3,841 sequences, 2,022 transitions, git_archive:31c16774)\n"
            "  [PASS] verify_arb_partition_r19.py        | rc=0 | div=  0 |  0.40s | 17,043 checks "
            "(3 tracked upstream)\n"
            "  OVERALL: PASS  |  TOTAL CHECKS/CASES: 184,420  |  TOTAL DIVERGENCES: 0  |  ELAPSED: 26.71s\n"
        )
        overall, total_checks, total_divs, suites = _parse_run_all_summary(sample)
        self.assertEqual((overall, total_checks, total_divs), ("PASS", 184_420, 0))
        self.assertEqual(set(suites), set(MIN_SUITE_CHECKS))
        for script, min_cnt in MIN_SUITE_CHECKS.items():
            st, rc, divs, cnt = suites[script]
            self.assertEqual((st, rc, divs), ("PASS", 0, 0))
            self.assertGreaterEqual(cnt, min_cnt)

    def test_execution_state_machine_git_free_fallback(self) -> None:
        """P1-1 regression: `.git`-free release tarball without `surebet/execution/` falls back cleanly."""
        src_script = VERIFY_DIR / "verify_execution_state_machine.py"
        with tempfile.TemporaryDirectory() as raw_td:
            root = Path(os.path.realpath(raw_td))
            verify_dst = root / "formal" / "verify"
            verify_dst.mkdir(parents=True, exist_ok=True)
            dst_script = verify_dst / "verify_execution_state_machine.py"
            shutil.copy2(src_script, dst_script)
            (root / "surebet").mkdir(exist_ok=True)
            (root / "surebet" / "__init__.py").write_text("", encoding="utf-8")

            env = os.environ.copy()
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env.pop("PYTHONPATH", None)

            proc = subprocess.run(
                [sys.executable, "-B", str(dst_script)],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"git-free fallback failed: rc={proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}",
            )
            start = proc.stdout.find("{")
            end = proc.stdout.rfind("}")
            self.assertGreater(end, start, f"missing JSON summary:\n{proc.stdout}")
            data = json.loads(proc.stdout[start : end + 1])
            self.assertEqual(data.get("status"), "PASS")
            self.assertEqual(data.get("source"), "spec_only_no_git")
            self.assertEqual(data.get("divergences"), [])
            self.assertGreaterEqual(
                int(data.get("total_invariant_checks", 0)),
                MIN_SUITE_CHECKS["verify_execution_state_machine.py"],
            )

            strict_proc = subprocess.run(
                [sys.executable, "-B", str(dst_script), "--require-python"],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(
                strict_proc.returncode,
                0,
                "--require-python must exit non-zero in a .git-free dir without surebet/execution/",
            )


class FormalAdversarialGateTests(unittest.TestCase):
    """Unweakened 6-suite adversarial formal verifier CI gate."""

    def test_formal_adversarial_run_all(self) -> None:
        total_checks, _elapsed, suites = run_adversarial(quiet=True)
        self.assertGreaterEqual(total_checks, MIN_TOTAL_CHECKS)
        self.assertEqual(set(suites), set(MIN_SUITE_CHECKS))

    def test_run_all_in_git_free_release_archive(self) -> None:
        """P1-1 regression: full `run_all.py` passes inside a `.git`-free release archive."""
        with tempfile.TemporaryDirectory() as raw_td:
            root = Path(os.path.realpath(raw_td))
            shutil.copytree(
                VERIFY_DIR,
                root / "formal" / "verify",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            shutil.copytree(
                REPO_ROOT / "surebet",
                root / "surebet",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "execution"),
            )
            self.assertFalse((root / ".git").exists())
            self.assertFalse((root / "surebet" / "execution").exists())

            env = os.environ.copy()
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env.pop("PYTHONPATH", None)

            proc = subprocess.run(
                [sys.executable, "-B", str(root / "formal" / "verify" / "run_all.py"), "--quiet"],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"run_all.py failed in .git-free archive: rc={proc.returncode}\n"
                f"stdout={proc.stdout[-2000:]}\nstderr={proc.stderr[-1000:]}",
            )
            overall, total_checks, total_divs, suites = _parse_run_all_summary(proc.stdout)
            self.assertEqual((overall, total_divs), ("PASS", 0))
            self.assertGreaterEqual(total_checks, MIN_TOTAL_CHECKS)
            self.assertEqual(set(suites), set(MIN_SUITE_CHECKS))
            for script, min_cnt in MIN_SUITE_CHECKS.items():
                st, rc, divs, cnt = suites[script]
                self.assertEqual((st, rc, divs), ("PASS", 0, 0), (script, suites[script]))
                self.assertGreaterEqual(cnt, min_cnt, (script, cnt, min_cnt))
            self.assertIn("spec_only_no_git", proc.stdout)


def run(*, static_only: bool = False, run_lake: bool = False, quiet: bool = False) -> None:
    rep = run_static(run_lake=run_lake)
    print(
        f"formal_tests static: PASS ({rep.total_public_theorems} public theorems, "
        f"{rep.total_printed_axioms}/{rep.total_public_theorems} #print axioms, "
        f"0 sorry/admit/custom-axiom, {rep.elapsed_s:.3f}s)"
    )
    if not static_only:
        total_checks, elapsed, _suites = run_adversarial(quiet=quiet)
        print(
            f"formal_tests adversarial: PASS ({total_checks:,d} checks/cases, "
            f"0 divergences, {elapsed:.2f}s)"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Surebet formal verification CI gate.")
    parser.add_argument(
        "--static-only",
        action="store_true",
        help="Run only the fast Lean 4 static integrity & harness audit (~0.1s).",
    )
    parser.add_argument(
        "--lake",
        action="store_true",
        help="Require `lake build` in formal/lean and verify zero sorryAx / standard axioms only.",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Pass --quiet to formal/verify/run_all.py.",
    )
    args = parser.parse_args(argv)
    try:
        run(static_only=args.static_only, run_lake=args.lake, quiet=args.quiet)
    except AssertionError as exc:
        print(f"FORMAL CI GATE FAILED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
