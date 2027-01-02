#!/usr/bin/env python3
"""Static Lean 4 proof-integrity & formal harness auditor (and optional `lake build` gate).

Verifies without requiring `lean`/`lake`/`elan` to be installed:
  1. `formal/lean/lean-toolchain` is pinned (`leanprover/lean4:vX.Y.Z`).
  2. `formal/lean/lakefile.toml` roots match the `.lean` modules in `formal/lean/` 1-to-1.
  3. Every `.lean` module is pure Lean 4 `Init` only:
     - 0 external `import` statements,
     - 0 `sorry`, `admit`, custom `axiom`, `unsafe`, `partial`, `opaque`, `extern`,
       `implemented_by`, `native_decide`, or non-`Init` Mathlib tactics.
  4. Every public `theorem`/`lemma` across all modules has an exact matching `#print axioms`
     directive (100% 1-to-1 coverage; 0 missing, 0 stray).
  5. All Python formal verifier scripts in `formal/verify/` exist, parse cleanly, and
     `formal/verify/run_all.py` wires all six domain suites.

With `--lake`: additionally invokes `lake build` followed by `lake env lean <root>.lean`
for every root in `formal/lean/`, and asserts exit 0, zero `sorryAx`, only standard
Lean 4 core axioms (`propext`, `Classical.choice`, `Quot.sound`), and that every public
theorem actually emitted an axiom report line (preventing warm-cache no-op bypasses).
"""

from __future__ import annotations

import argparse
import ast
import re
import shutil
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FORMAL_DIR = REPO_ROOT / "formal"
LEAN_DIR = FORMAL_DIR / "lean"
VERIFY_DIR = FORMAL_DIR / "verify"

EXPECTED_ROOTS = (
    "ArbPartition",
    "WholeEuroAlloc",
    "LedgerInvariants",
    "SubsetIdentity",
    "ExecutionStateMachine",
    "ArbPartitionR19",
)
EXPECTED_MIN_PUBLIC_THEOREMS = {
    "ArbPartition": 44,
    "WholeEuroAlloc": 40,
    "LedgerInvariants": 113,
    "SubsetIdentity": 44,
    "ExecutionStateMachine": 148,
    "ArbPartitionR19": 66,
}
EXPECTED_VERIFIER_SCRIPTS = (
    "verify_arb_partition.py",
    "verify_whole_euro_alloc.py",
    "verify_ledger_invariants.py",
    "verify_subset_identity.py",
    "verify_execution_state_machine.py",
    "verify_arb_partition_r19.py",
)

# Forbidden proof-cheating constructs and non-Init tactics (checked on comment-stripped code)
FORBIDDEN_KEYWORDS = (
    "sorry",
    "sorryAx",
    "admit",
    "axiom",
    "lcProof",
    "ofReduceBool",
    "trustCompiler",
    "unsafe",
    "implemented_by",
    "extern",
    "native_decide",
    "partial",
    "opaque",
    "rcases",
    "linarith",
    "nlinarith",
    "ring",
    "ring_nf",
    "norm_num",
    "polyrith",
    "obtain",
    "aesop",
    "tauto",
    "push_neg",
    "by_contra",
    "field_simp",
    "positivity",
    "gcongr",
)

ALLOWED_LEAN_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})


@dataclass
class LeanModuleAudit:
    module: str
    path: Path
    lines: int
    imports: list[str] = field(default_factory=list)
    public_theorems: list[str] = field(default_factory=list)
    private_theorems: list[str] = field(default_factory=list)
    printed_axioms: list[str] = field(default_factory=list)
    missing_axioms: list[str] = field(default_factory=list)
    extra_axioms: list[str] = field(default_factory=list)
    forbidden_hits: list[str] = field(default_factory=list)
    lex_errors: list[str] = field(default_factory=list)
    decide_count: int = 0


@dataclass
class StaticAuditReport:
    toolchain: str
    roots: list[str]
    modules: list[LeanModuleAudit]
    errors: list[str]
    elapsed_s: float
    lake_checked: bool = False
    lake_available: bool = False
    lake_output: str = ""

    @property
    def total_public_theorems(self) -> int:
        return sum(len(m.public_theorems) for m in self.modules)

    @property
    def total_private_theorems(self) -> int:
        return sum(len(m.private_theorems) for m in self.modules)

    @property
    def total_printed_axioms(self) -> int:
        return sum(len(m.printed_axioms) for m in self.modules)

    @property
    def passed(self) -> bool:
        return not self.errors


def strip_lean_comments(source: str, filename: str = "<lean>") -> tuple[str, list[str]]:
    """Strip Lean 4 `--` line comments and nested `/- ... -/` block comments, preserving newlines.

    Returns `(stripped_code, lex_errors)`. Reports unbalanced block comments (`/-` without `-/`
    or stray `-/` at depth 0) and unterminated string literals so hidden code cannot evade scans.
    """
    out: list[str] = []
    lex_errors: list[str] = []
    i = 0
    n = len(source)
    depth = 0
    in_string = False
    line_no = 1
    comment_open_lines: list[int] = []
    string_open_line = 0

    while i < n:
        ch = source[i]
        if depth == 0 and in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                nxt = source[i + 1]
                out.append(nxt)
                if nxt == "\n":
                    line_no += 1
                i += 2
                continue
            if ch == "\n":
                line_no += 1
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if depth == 0 and ch == '"':
            in_string = True
            string_open_line = line_no
            out.append(ch)
            i += 1
            continue
        if depth == 0 and source[i : i + 2] == "--":
            while i < n and source[i] != "\n":
                i += 1
            continue
        if source[i : i + 2] == "/-":
            depth += 1
            comment_open_lines.append(line_no)
            i += 2
            continue
        if source[i : i + 2] == "-/":
            if depth > 0:
                depth -= 1
                comment_open_lines.pop()
            else:
                lex_errors.append(f"{filename}:{line_no}: stray closing block comment '-/'")
            i += 2
            continue
        if ch == "\n":
            line_no += 1
        if depth == 0:
            out.append(ch)
        elif ch == "\n":
            out.append("\n")
        i += 1

    if depth != 0:
        lex_errors.append(
            f"{filename}:{comment_open_lines[-1]}: unclosed block comment '/-' (depth={depth} at EOF)"
        )
    if in_string:
        lex_errors.append(f"{filename}:{string_open_line}: unterminated string literal at EOF")
    return "".join(out), lex_errors


def audit_lean_module(path: Path) -> LeanModuleAudit:
    raw = path.read_text(encoding="utf-8")
    code, lex_errors = strip_lean_comments(raw, filename=path.name)
    lines = code.splitlines()
    mod = LeanModuleAudit(module=path.stem, path=path, lines=len(raw.splitlines()), lex_errors=lex_errors)

    ns_stack: list[list[str]] = []
    pub_set: list[str] = []
    priv_set: list[str] = []
    ax_list: list[str] = []

    def current_ns() -> list[str]:
        parts: list[str] = []
        for segs in ns_stack:
            parts.extend(segs)
        return parts

    for lineno, line in enumerate(lines, 1):
        stripped = line.strip()
        if re.match(r"^import\b", stripped):
            mod.imports.append(f"{path.name}:{lineno}: {stripped}")

        # Forbidden keyword scan (only exempt exact standalone `#print axioms <ident>` lines for `axiom`)
        is_print_axioms = bool(re.match(r"^#print\s+axioms\s+[A-Za-z0-9_'.]+$", stripped))
        for kw in FORBIDDEN_KEYWORDS:
            if kw == "axiom" and is_print_axioms:
                continue
            if re.search(rf"\b{kw}\b", line):
                mod.forbidden_hits.append(f"{path.name}:{lineno}: forbidden '{kw}' -> {stripped}")

        if re.search(r"\bdecide\b", line):
            mod.decide_count += 1

        m_ns = re.match(r"^namespace\s+([A-Za-z0-9_.]+)\s*$", stripped)
        if m_ns:
            ns_stack.append(m_ns.group(1).split("."))
            continue

        m_end = re.match(r"^end(?:\s+([A-Za-z0-9_.]+))?\s*$", stripped)
        if m_end and ns_stack:
            target = m_end.group(1)
            if target is None or ns_stack[-1] == target.split("."):
                ns_stack.pop()
            continue

        m_priv = re.match(r"^private\s+(?:theorem|lemma)\s+([A-Za-z0-9_'.]+)\b", stripped)
        if m_priv:
            full = ".".join(current_ns() + m_priv.group(1).split("."))
            priv_set.append(full)
            continue

        m_pub = re.match(r"^(?:@\[[^\]]+\]\s*)*(?:protected\s+)?(?:theorem|lemma)\s+([A-Za-z0-9_'.]+)\b", stripped)
        if m_pub:
            full = ".".join(current_ns() + m_pub.group(1).split("."))
            pub_set.append(full)
            continue

        m_ax = re.match(r"^#print\s+axioms\s+([A-Za-z0-9_'.]+)\s*$", stripped)
        if m_ax:
            ref_parts = m_ax.group(1).split(".")
            ns = current_ns()
            # Resolve relative to open namespaces if not already fully qualified
            if ns and ref_parts[: len(ns)] != ns:
                resolved = ".".join(ns + ref_parts)
            else:
                resolved = ".".join(ref_parts)
            ax_list.append(resolved)

    mod.public_theorems = pub_set
    mod.private_theorems = priv_set
    mod.printed_axioms = ax_list

    ax_seen = set(ax_list)
    pub_seen = set(pub_set)
    mod.missing_axioms = [t for t in pub_set if t not in ax_seen]
    mod.extra_axioms = [a for a in ax_list if a not in pub_seen]
    return mod


_RE_LEAN_WARNING = re.compile(
    r"^[ \t]*(?:warning:|[^'\s:]+:\d+:\d+:[ \t]+warning:)",
    re.IGNORECASE,
)


def verify_no_lean_warnings(output: str) -> list[str]:
    """Fail if Lean or Lake emitted any compiler/linter warning line."""
    errors: list[str] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if _RE_LEAN_WARNING.match(line):
            errors.append(f"Lean/Lake emitted warning: {line}")
    return errors


def verify_lake_axiom_output(output: str, expected_theorems: set[str]) -> list[str]:
    """Validate Lean `#print axioms` output against allowed core axioms and expected theorem set.

    Supports both single-line and Lean 4 pretty-printer multiline wrapped outputs
    (e.g. long theorem names whose `[propext, Classical.choice, Quot.sound]` list
    wraps across multiple lines).
    """
    errors: list[str] = []
    seen_theorems: set[str] = set()
    re_prefix = r"^[ \t]*(?:(?:info|warning):[ \t]+)?(?:[^'\s:]+:\d+:\d+:[ \t]+(?:(?:info|warning):[ \t]+)?)?"
    re_depends = re.compile(
        re_prefix + r"'([A-Za-z0-9_'.]+)'\s+depends\s+on\s+axioms:\s*\[([^\]]*)\][ \t]*$",
        re.MULTILINE,
    )
    re_none = re.compile(
        re_prefix + r"'([A-Za-z0-9_'.]+)'\s+does\s+not\s+depend\s+on\s+any\s+axioms[ \t]*$",
        re.MULTILINE,
    )

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if "sorryAx" in line or "uses 'sorry'" in line:
            errors.append(f"Lean reported sorry: {line}")

    for m_dep in re_depends.finditer(output):
        thm = m_dep.group(1)
        seen_theorems.add(thm)
        axioms = {a.strip() for a in m_dep.group(2).split(",") if a.strip()}
        disallowed = sorted(axioms - ALLOWED_LEAN_AXIOMS)
        if disallowed:
            compact = re.sub(r"\s+", " ", m_dep.group(0).strip())
            errors.append(f"non-standard Lean axioms {disallowed} on '{thm}': {compact}")

    for m_none in re_none.finditer(output):
        seen_theorems.add(m_none.group(1))

    missing = sorted(expected_theorems - seen_theorems)
    if missing:
        errors.append(
            f"Lean `#print axioms` output missing {len(missing)}/{len(expected_theorems)} "
            f"expected public theorems (possible warm-cache no-op): {missing[:5]}"
        )
    return errors


def run_lake_build(
    lean_dir: Path,
    roots: list[str],
    expected_theorems: set[str],
) -> tuple[bool, str, list[str]]:
    lake = shutil.which("lake")
    if not lake:
        return False, "", ["`lake` binary not found in PATH; install Lean 4 (elan) to run `lake build`"]

    outputs: list[str] = []
    errors: list[str] = []

    proc = subprocess.run(
        [lake, "build"],
        cwd=str(lean_dir),
        capture_output=True,
        text=True,
    )
    build_out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    if build_out.strip():
        outputs.append(build_out.strip())
    if proc.returncode != 0:
        errors.append(f"`lake build` failed with exit code {proc.returncode}")
    errors.extend(verify_no_lean_warnings(build_out))

    # Run `lake env lean <root>.lean` explicitly so `#print axioms` is ALWAYS evaluated
    # even when `.lake/build` already has warm cached `.olean` artifacts.
    lean_outputs: list[str] = []
    for root in roots:
        lp = subprocess.run(
            [lake, "env", "lean", f"{root}.lean"],
            cwd=str(lean_dir),
            capture_output=True,
            text=True,
        )
        root_out = (lp.stdout or "") + ("\n" + lp.stderr if lp.stderr else "")
        if root_out.strip():
            lean_outputs.append(root_out.strip())
        if lp.returncode != 0:
            errors.append(f"`lake env lean {root}.lean` failed with exit code {lp.returncode}")

    combined_lean = "\n".join(lean_outputs)
    if combined_lean:
        outputs.append(combined_lean)
    errors.extend(verify_no_lean_warnings(combined_lean))
    errors.extend(verify_lake_axiom_output(combined_lean, expected_theorems))
    return True, "\n".join(outputs).strip(), errors


def audit_formal(
    *,
    formal_dir: Path = FORMAL_DIR,
    run_lake: bool = False,
) -> StaticAuditReport:
    t0 = time.monotonic()
    lean_dir = formal_dir / "lean"
    verify_dir = formal_dir / "verify"
    errors: list[str] = []

    # 1. Toolchain check
    tc_path = lean_dir / "lean-toolchain"
    toolchain = ""
    if not tc_path.is_file():
        errors.append(f"missing {tc_path}")
    else:
        toolchain = tc_path.read_text(encoding="utf-8").strip()
        if not re.match(r"^leanprover/lean4:v\d+\.\d+\.\d+$", toolchain):
            errors.append(f"unexpected lean-toolchain pin: {toolchain!r}")

    # 2. lakefile.toml check
    lf_path = lean_dir / "lakefile.toml"
    roots: list[str] = []
    if not lf_path.is_file():
        errors.append(f"missing {lf_path}")
    else:
        data = tomllib.loads(lf_path.read_text(encoding="utf-8"))
        libs = data.get("lean_lib") or []
        for lib in libs:
            for root in lib.get("roots") or []:
                roots.append(str(root))
        if tuple(roots) != EXPECTED_ROOTS:
            errors.append(f"lakefile.toml roots={roots!r}, expected {list(EXPECTED_ROOTS)!r}")

    # 3. Verify 1-to-1 correspondence between lakefile roots and `.lean` files
    disk_modules = sorted(p.stem for p in lean_dir.glob("*.lean")) if lean_dir.is_dir() else []
    if set(disk_modules) != set(roots):
        errors.append(f".lean files on disk {disk_modules!r} != lakefile roots {sorted(roots)!r}")

    # 4. Audit every `.lean` module
    modules: list[LeanModuleAudit] = []
    for root in roots:
        p = lean_dir / f"{root}.lean"
        if not p.is_file():
            errors.append(f"missing Lean proof file: {p}")
            continue
        mod = audit_lean_module(p)
        modules.append(mod)
        if mod.lex_errors:
            errors.extend(mod.lex_errors)
        if mod.imports:
            errors.extend(f"external import not allowed (Init-only): {x}" for x in mod.imports)
        if mod.forbidden_hits:
            errors.extend(mod.forbidden_hits)
        if mod.missing_axioms:
            errors.append(f"{p.name}: missing #print axioms for {len(mod.missing_axioms)} theorems: {mod.missing_axioms[:5]}")
        if mod.extra_axioms:
            errors.append(f"{p.name}: #print axioms for unknown theorems: {mod.extra_axioms[:5]}")
        if len(mod.printed_axioms) != len(set(mod.printed_axioms)):
            errors.append(f"{p.name}: duplicate #print axioms entries detected")
        min_expected = EXPECTED_MIN_PUBLIC_THEOREMS.get(root, 1)
        if len(mod.public_theorems) < min_expected:
            errors.append(
                f"{p.name}: public theorem count {len(mod.public_theorems)} < expected minimum {min_expected}"
            )

    # 5. Audit formal/verify/ runner and all 6 adversarial verifier scripts
    run_all_path = verify_dir / "run_all.py"
    if not run_all_path.is_file():
        errors.append(f"missing {run_all_path}")
    else:
        src = run_all_path.read_text(encoding="utf-8")
        try:
            ast.parse(src, filename=str(run_all_path))
        except SyntaxError as exc:
            errors.append(f"syntax error in {run_all_path}: {exc}")
        for script_name in EXPECTED_VERIFIER_SCRIPTS:
            if script_name not in src:
                errors.append(f"run_all.py does not wire {script_name}")
            sp = verify_dir / script_name
            if not sp.is_file():
                errors.append(f"missing verifier script: {sp}")
            else:
                try:
                    ast.parse(sp.read_text(encoding="utf-8"), filename=str(sp))
                except SyntaxError as exc:
                    errors.append(f"syntax error in {sp}: {exc}")
        for extra_name in ("verify_pilot_r35.py", "verify_pilot_v2.py", "test_pilot_v2.py"):
            extra_sp = verify_dir / extra_name
            if extra_sp.is_file():
                try:
                    ast.parse(extra_sp.read_text(encoding="utf-8"), filename=str(extra_sp))
                except SyntaxError as exc:
                    errors.append(f"syntax error in {extra_sp}: {exc}")

    # 6. Optional live `lake build` verification
    lake_available = shutil.which("lake") is not None
    lake_checked = False
    lake_output = ""
    if run_lake:
        expected_theorems = {t for m in modules for t in m.public_theorems}
        lake_checked, lake_output, lake_errs = run_lake_build(lean_dir, roots, expected_theorems)
        errors.extend(lake_errs)

    return StaticAuditReport(
        toolchain=toolchain,
        roots=roots,
        modules=modules,
        errors=errors,
        elapsed_s=time.monotonic() - t0,
        lake_checked=lake_checked,
        lake_available=lake_available,
        lake_output=lake_output,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Static Lean 4 proof-integrity and formal harness audit.")
    parser.add_argument(
        "--lake",
        action="store_true",
        help="Also run `lake build` in formal/lean and verify zero sorryAx / standard axioms only.",
    )
    parser.add_argument("-q", "--quiet", action="store_true", help="Print only the summary line.")
    args = parser.parse_args(argv)

    rep = audit_formal(run_lake=args.lake)
    if not args.quiet:
        print("=== Lean 4 Static Proof-Integrity Audit (check_lean_static.py) ===")
        print(f"  Toolchain : {rep.toolchain}")
        print(f"  Roots     : {', '.join(rep.roots)}")
        print(f"  Lake bin  : {'installed' if rep.lake_available else 'not installed locally'}")
        for m in rep.modules:
            print(
                f"  - {m.path.name:24s}: {m.lines:4d} lines | "
                f"{len(m.public_theorems):2d} public + {len(m.private_theorems):2d} private theorems | "
                f"{len(m.printed_axioms):2d} #print axioms | "
                f"imports={len(m.imports)} | forbidden={len(m.forbidden_hits)}"
            )
    status = "PASS" if rep.passed else "FAIL"
    print(
        f"FORMAL LEAN STATIC AUDIT: {status} | "
        f"{rep.total_public_theorems} public theorems (+{rep.total_private_theorems} private) | "
        f"{rep.total_printed_axioms}/{rep.total_public_theorems} #print axioms | "
        f"0 sorry/admit/custom-axiom | {rep.elapsed_s:.3f}s"
        if rep.passed
        else f"FORMAL LEAN STATIC AUDIT: FAIL ({len(rep.errors)} errors) | {rep.elapsed_s:.3f}s"
    )
    if rep.errors:
        for err in rep.errors:
            print(f"  ERROR: {err}", file=sys.stderr)
    return 0 if rep.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
