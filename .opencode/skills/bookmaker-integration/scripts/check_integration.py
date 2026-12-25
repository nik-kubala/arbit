#!/usr/bin/env python3
"""Gate for a bookmaker integration: structure, boundaries, docs, evidence freshness, fixture hygiene,
Odds Inspector compatibility (via check_inspector.py).

Run from the repository root with the project interpreter:
    python .opencode/skills/bookmaker-integration/scripts/check_integration.py <key> [--inspector <worktree>]

Exit 0 = every check passed. Exit 1 = list of failures. Exit 2 = everything passed, including the Odds Inspector
compatibility check itself, but an adapter integrated before that gate still lacks its VERIFICATION.md section
(documentation migration, references/inspector.md). This does NOT run the test suites and cannot judge whether
market semantics are right – it catches the mechanical ways an integration ends up incomplete or silently lossy.
"""
from __future__ import annotations

import argparse
import importlib
import re
import subprocess
import sys
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
TEMPLATES = SKILL / "templates"
DOCS = ("INTEGRATION.md", "COVERAGE.md", "VERIFICATION.md")
ENGINE_KEY = re.compile(r"""["'](h2h|h2h_regtime|1h_h2h|set1_h2h|dc|dnb|btts|(rt_|sets_|pts_|home_|away_)?(totals|ah)_[^"']*)["']""")
SECRET = re.compile(r"(?i)\b(set-cookie|cookie|authorization|x-csrf-token|x-auth-token)\b\s*[\"':=]|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.")
TEXT_SUFFIXES = {".json", ".jsonl", ".txt", ".har", ".md"}
INSPECTOR_SECTION = "## Kompatibilita s inšpektorom kurzov"
# Adapters integrated before the inspector gate (2026-11). For them only, a MISSING inspector section is a pending
# documentation migration (exit 2), never a pass: check_inspector.py must still succeed. Delete a key once migrated.
INSPECTOR_DOCS_MIGRATION: frozenset[str] = frozenset()


def headings(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.startswith("## ")]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("key")
    ap.add_argument("--root", type=Path, default=Path.cwd())
    ap.add_argument("--inspector", type=Path, help="worktree with the Odds Inspector, passed to check_inspector.py")
    a = ap.parse_args()
    root = a.root.resolve()
    pkg = root / "surebet" / "bookmakers" / a.key
    fails: list[str] = []
    notes: list[str] = []
    migrate: list[str] = []

    def fail(msg: str) -> None:
        fails.append(msg)

    if not (pkg / "__init__.py").exists():
        print(f"FAIL: {pkg} is not a package (run from the repository root)")
        return 1
    sys.path.insert(0, str(root))

    # 1. registration and adapter boundary
    try:
        from surebet.ingestion import registry
        from surebet.ingestion.adapter import Adapter
        info = registry.infos().get(a.key)
        if info is None:
            fail(f"__init__.py: INFO missing or INFO.key != {a.key!r} (registry does not see the adapter)")
        else:
            notes.append(f"INFO: {info.bookmaker} family={info.family} prematch={info.prematch} live={info.live} "
                         f"replaces={list(info.replaces)}")
        mod = importlib.import_module(f"surebet.bookmakers.{a.key}.adapter")
        if not callable(getattr(mod, "build", None)):
            fail("adapter.py: no build() – registry.build(key) cannot create the adapter")
        if not any(isinstance(v, type) and issubclass(v, Adapter) and v is not Adapter for v in vars(mod).values()):
            fail("adapter.py: no subclass of surebet.ingestion.adapter.Adapter")
    except Exception as exc:                                    # noqa: BLE001 – report any import failure
        fail(f"import failed: {type(exc).__name__}: {exc}")

    # 2. source boundaries (non-test modules of the package)
    for path in sorted(pkg.glob("*.py")):
        if path.name.startswith("tests"):
            continue
        text = path.read_text(encoding="utf-8")
        code = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
        for m in ENGINE_KEY.finditer(code):
            fail(f"{path.name}: scanner market key {m.group(0)} – adapters emit contract Semantics; keys are "
                 f"derived in surebet/ingestion/semantics.py")
        if re.search(r"from\s+\.\.\.?markets\s+import|from\s+surebet\.markets|import\s+surebet\.markets", code):
            fail(f"{path.name}: imports surebet.markets – engine vocabulary must not leak into the adapter")
        if re.search(r"os\.(getenv|environ)", code):
            fail(f"{path.name}: reads the environment directly – add the knob to surebet/config.py "
                 f"(+ web.py SETTINGS, .env.example)")
        if "NotImplementedError" in code:
            fail(f"{path.name}: NotImplementedError left from the template")
        if "{{" in text:
            fail(f"{path.name}: unrendered template placeholder")
        if path.name == "mapping.py" and re.search(r"time\.time\(\)|datetime\.now\(|utcnow\(", code):
            fail("mapping.py: reads the wall clock – observation/confirmation times must come from the caller")

    # 3. tests
    tests = pkg / "tests.py"
    rows = None
    if not tests.exists():
        fail("tests.py missing")
    else:
        text = tests.read_text(encoding="utf-8")
        if "NotImplementedError" in text:
            fail("tests.py: NotImplementedError left – implement the test or delete it and state why in COVERAGE.md")
        for name in ("def run(", "def recorded("):
            if name not in text:
                fail(f"tests.py: {name}…) missing")
        if "find_surebets" not in text and "testkit.surebets" not in text:
            fail("tests.py: no end-to-end arbitrage test (valid opportunity + false positives via "
                 "ingestion.testkit.surebets)")
        try:
            tmod = importlib.import_module(f"surebet.bookmakers.{a.key}.tests")
            rows = tmod.recorded()
            from surebet.ingestion import testkit
            problems = testkit.recorded_problems(rows)
            if not rows:
                fail("tests.recorded() returned nothing – coverage cannot be measured")
            for p in problems[:15]:
                fail(f"recorded(): {p}")
            if len(problems) > 15:
                fail(f"recorded(): … {len(problems) - 15} more problems")
        except Exception as exc:                                # noqa: BLE001
            fail(f"tests.recorded() failed: {type(exc).__name__}: {exc}")

    # 4. documents: exist, template headings in order, nothing left unfilled
    for name in DOCS:
        path = pkg / name
        if not path.exists():
            fail(f"{name} missing")
            continue
        text = path.read_text(encoding="utf-8")
        want, have = headings((TEMPLATES / name).read_text(encoding="utf-8")), headings(text)
        if name == "VERIFICATION.md" and INSPECTOR_SECTION not in have and a.key in INSPECTOR_DOCS_MIGRATION:
            want.remove(INSPECTOR_SECTION)
            migrate.append(f"VERIFICATION.md: add section {INSPECTOR_SECTION[3:]!r} from the template and answer the "
                           f"checklist of references/inspector.md with this run's check_inspector.py result")
        elif name == "VERIFICATION.md" and a.key in INSPECTOR_DOCS_MIGRATION:
            notes.append(f"inspector section present – remove {a.key!r} from INSPECTOR_DOCS_MIGRATION")
        missing = [h for h in want if h not in have]
        if missing:
            fail(f"{name}: missing sections {missing}")
        elif [h for h in have if h in want] != want:
            fail(f"{name}: sections out of template order")
        if "{{" in text or "<!--" in text:
            fail(f"{name}: template placeholder or guidance comment left")
        for h in want:
            body = text.split(h, 1)[1].split("\n## ", 1)[0].strip() if h in text else ""
            if len(body) < 40:
                fail(f"{name}: section {h!r} is empty or a stub")

    # 5. COVERAGE.md numbers match the current recorded data
    cov = pkg / "COVERAGE.md"
    if cov.exists() and rows:
        res = subprocess.run([sys.executable, "-m", "surebet.ingestion", "evidence", a.key], cwd=root,
                             capture_output=True, text=True, timeout=600)
        table = [line for line in res.stdout.splitlines() if line.startswith("| ") and not line.startswith("| Záznam")]
        if res.returncode != 0 or not table:
            fail(f"`python -m surebet.ingestion evidence {a.key}` failed (rc {res.returncode}): "
                 f"{(res.stdout + res.stderr).strip()[-300:]}")
        else:
            norm = re.sub(r"\s+", " ", cov.read_text(encoding="utf-8"))
            stale = [line for line in table if re.sub(r"\s+", " ", line) not in norm]
            for line in stale[:5]:
                fail(f"COVERAGE.md: evidence row not present / outdated: {line}")
            notes.append(f"evidence rows: {len(table)}, stale: {len(stale)}")

    # 6. fixtures: nothing credential-like
    fixtures = [p for p in pkg.rglob("*") if p.is_file() and "fixtures" in p.parts]
    for path in fixtures:
        if path.suffix == ".har":
            fail(f"{path.relative_to(pkg)}: raw HAR must not be committed (cookies/session) – extract response bodies")
        if path.suffix in TEXT_SUFFIXES and path.stat().st_size < 64 * 2**20:
            m = SECRET.search(path.read_text(encoding="utf-8", errors="replace"))
            if m:
                fail(f"{path.relative_to(pkg)}: credential-like content ({m.group(0)[:16].strip()}…)")
    if not fixtures:
        notes.append("no fixtures/ in the package (fine only if recorded() reads captures from elsewhere in the repo)")

    # 7. Odds Inspector compatibility (references/inspector.md)
    cmd = [sys.executable, str(SKILL / "scripts" / "check_inspector.py"), a.key, "--root", str(root)]
    if a.inspector:
        cmd += ["--inspector", str(a.inspector)]
    res = subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=900)
    out = (res.stdout + res.stderr).strip()
    if res.returncode != 0:
        fail(f"check_inspector.py failed (rc {res.returncode}): {out[-600:]}")
    elif "NOT PERFORMED" in out:
        ver = pkg / "VERIFICATION.md"
        text = ver.read_text(encoding="utf-8") if ver.exists() else ""
        section = text.split(INSPECTOR_SECTION, 1)[1].split("\n## ", 1)[0] if INSPECTOR_SECTION in text else ""
        if not migrate and "NOT PERFORMED" not in section:
            fail("Inspector E2E not performed and VERIFICATION.md „Kompatibilita s inšpektorom kurzov“ does not say "
                 "`Inspector E2E: NOT PERFORMED` with the reason (or pass --inspector <worktree>)")
        notes.append("inspector: contract only, E2E NOT PERFORMED")
    else:
        notes.append("inspector: " + out.splitlines()[-1])

    for n in notes:
        print(f"note: {n}")
    if fails:
        print(f"\nFAIL: {len(fails)} problem(s) in surebet/bookmakers/{a.key}")
        for f in fails + migrate:
            print(f"  - {f}")
        return 1
    if migrate:
        print(f"\nMIGRATION PENDING: surebet/bookmakers/{a.key} passes every check of this gate, including "
              f"check_inspector.py ({'contract only' if 'NOT PERFORMED' in out else 'contract + inspector E2E'}); "
              f"only the documentation predates the inspector gate:")
        for m in migrate:
            print(f"  - {m}")
        print("Not a functional failure, not a full pass. Migration: references/inspector.md → "
              "„Migrating an adapter integrated before the gate“.")
        return 2
    print(f"\nOK: surebet/bookmakers/{a.key} passes the integration gate "
          f"(still required: python -m surebet.tests on 3.11 and 3.14, isolated demo)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
