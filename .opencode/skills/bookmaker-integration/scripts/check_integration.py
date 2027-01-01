#!/usr/bin/env python3
"""Gate for a bookmaker integration: structure, boundaries, docs, evidence freshness, fixture hygiene,
Odds Inspector compatibility (via check_inspector.py).

Run with the project interpreter:
    python .opencode/skills/bookmaker-integration/scripts/check_integration.py <key>|--all [--root <repo>]

Exit 0 = every check passed. Exit 1 = failures. Exit 2 = invalid arguments.
This does NOT run the test suites and cannot judge whether
market semantics are right – it catches the mechanical ways an integration ends up incomplete or silently lossy.
"""
from __future__ import annotations

import argparse
import gzip
import importlib
import os
import re
import select
import signal
import subprocess
import sys
import tempfile
import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
TEMPLATES = SKILL / "templates"
DOCS = ("INTEGRATION.md", "COVERAGE.md", "VERIFICATION.md")
ENGINE_KEY = re.compile(r"""["'](h2h|h2h_regtime|1h_h2h|set1_h2h|dc|dnb|btts|(rt_|sets_|pts_|home_|away_)?(totals|ah)_[^"']*)["']""")
SECRET = re.compile(r"(?i)\b(set-cookie|cookie|authorization|x-csrf-token|x-auth-token)\b\s*[\"':=]|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.")
TEXT_SUFFIXES = {".json", ".jsonl", ".txt", ".har", ".md"}
INSPECTOR_SECTION = "## Kompatibilita s inšpektorom kurzov"


def headings(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.startswith("## ")]


def all_keys(root, required):
    # Do not let a failed registry import (or a missing __init__.py) silently shrink the gate.
    packages = root / "surebet" / "bookmakers"
    return sorted(set(required) | {
        p.name for p in packages.iterdir() if p.is_dir() and not p.name.startswith("_")
        and any((p / name).is_file() for name in ("__init__.py", "adapter.py", "tests.py"))
    })


def recordings(raw):
    rows = [(label, list(fixtures)) for label, fixtures in raw]
    if not rows:
        raise ValueError("empty recorded()")
    return rows


def evidence_matches(actual, documented):
    def table(text):
        lines = iter(text.splitlines())
        for line in lines:
            if line.startswith("| Záznam"):
                rows = [line]
                for row in lines:
                    if not row.startswith("|"):
                        break
                    if row.startswith("| "):
                        rows.append(row)
                return [re.sub(r"\s+", " ", row.strip()) for row in rows] if len(rows) > 1 else []
        return []

    expected = table(actual)
    return bool(expected) and expected == table(documented)


def fixture_problem(path):
    suffixes = [s.lower() for s in path.suffixes]
    if ".har" in suffixes:
        return "raw HAR must not be committed"
    if not TEXT_SUFFIXES.intersection(suffixes) and ".gz" not in suffixes:
        return None
    opener = gzip.open if path.suffix.lower() == ".gz" else open
    with opener(path, "rt", encoding="utf-8", errors="replace") as stream:
        tail = ""
        while chunk := stream.read(1024 * 1024):
            if SECRET.search(tail + chunk):
                return "credential-like content"
            tail = chunk[-4096:]
    return None


CHILD_GRACE = 20  # Includes the Inspector's 15 s history flush.
WORKER_GRACE = 30  # --all must allow the per-key worker to finish its own escalation and reap.


class _Cancelled(BaseException):
    """KeyboardInterrupt makes Popen.communicate reap a leader before we can clean up its group."""


class _Cancellation:
    """Defer signals across spawn and final reap, including gaps between cleanup steps."""

    def __init__(self, stack):
        self.pending = self.armed = False
        self.cancelled = False
        self.command_timeout = None
        if threading.current_thread() is threading.main_thread():
            stack.push(self._finish)  # Runs after the streams close and handlers are restored.
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                previous = signal.signal(sig, self)
                stack.callback(signal.signal, sig, previous)

    def __call__(self, sig, frame):
        self.cancelled = True
        self.pending = True
        if self.armed:
            self.armed = False
            raise _Cancelled

    @contextmanager
    def interruptible(self):
        try:
            self.armed = True
            if self.pending:
                raise _Cancelled
            yield
        finally:
            self.armed = False
            self.pending = False

    def _finish(self, exc_type, exc, tb):
        # A late signal overrides success or the original command timeout, never a cleanup failure.
        if self.cancelled and (exc is None or exc is self.command_timeout):
            raise KeyboardInterrupt from exc


def _signal_group(proc, sig):
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        # Darwin can return EPERM just before the exiting leader becomes waitable.
        # Only a confirmed exit permits treating this as an empty group.
        if sys.platform == "darwin":
            try:
                proc.wait(timeout=0.25)
                return
            except subprocess.TimeoutExpired:
                pass
        raise


def _stop_group(proc, lifetime, cancellation, *, worker):
    if proc.returncode is not None:
        return
    # The leader keeps the pipe open until exit. Wait for EOF without reaping it:
    # its PID cannot be reused as another group's ID before our final signal.
    try:
        _signal_group(proc, signal.SIGTERM)
        if worker:
            # A second Ctrl-C must not cut off the worker while it owns a nested session.
            select.select([lifetime], [], [], WORKER_GRACE)
        else:
            with cancellation.interruptible():
                select.select([lifetime], [], [], CHILD_GRACE)
    except (_Cancelled, KeyboardInterrupt):
        pass  # Repeated cancellation of a leaf escalates immediately.
    finally:
        # Even a cooperative leader may have left a TERM-ignoring descendant.
        try:
            _signal_group(proc, signal.SIGKILL)
        finally:
            proc.wait(timeout=5)


def run_child(cmd, *, capture_output=False, timeout=None, worker=False):
    """One owned session per key and per bounded check. Only the key owns nested sessions."""
    pipe = subprocess.PIPE if capture_output else None
    with ExitStack() as stack:
        cancellation = _Cancellation(stack)
        lifetime, writer = os.pipe()
        stack.callback(os.close, lifetime)
        try:
            proc = subprocess.Popen(cmd, stdout=pipe, stderr=pipe, text=True, start_new_session=True,
                                    pass_fds=(writer,))
        finally:
            os.close(writer)
        if capture_output:
            stack.callback(proc.stdout.close)
            stack.callback(proc.stderr.close)
        try:
            with cancellation.interruptible():
                out, err = proc.communicate(timeout=timeout)
        except BaseException as exc:
            if isinstance(exc, subprocess.TimeoutExpired):
                cancellation.command_timeout = exc
            _stop_group(proc, lifetime, cancellation, worker=worker)
            if isinstance(exc, _Cancelled):
                raise KeyboardInterrupt from None
            raise
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def check(root, key, inspector):
    pkg = root / "surebet" / "bookmakers" / key
    docs = root / "docs" / "bookmakers" / key
    if not docs.is_dir():
        docs = pkg  # packages with colocated evidence, including Chance
    elif any((pkg / name).exists() for name in DOCS):
        print(f"FAIL: {key}: duplicate documentation locations")
        return 1
    fails: list[str] = []
    notes: list[str] = []

    def fail(msg: str) -> None:
        fails.append(msg)

    if not (pkg / "__init__.py").exists():
        print(f"FAIL: {pkg} is not a package (run from the repository root)")
        return 1

    # 1. registration and adapter boundary
    try:
        from surebet.ingestion import registry
        from surebet.ingestion.adapter import Adapter
        info = registry.infos().get(key)
        if info is None:
            fail(f"__init__.py: missing/invalid INFO ({registry.discovery_errors().get(key, 'not found')})")
        else:
            notes.append(f"INFO: {info.bookmaker} family={info.family} prematch={info.prematch} live={info.live} "
                         f"replaces={list(info.replaces)}")
        mod = importlib.import_module(f"surebet.bookmakers.{key}.adapter")
        from surebet import config
        # Explicit offline export for remote-only adapters. Never call start(), collect() or a browser.
        config.INGEST_REMOTE = {key: "https://export.invalid"}
        registry.build(key)
        if not any(isinstance(v, type) and issubclass(v, Adapter) and v is not Adapter for v in vars(mod).values()):
            fail("adapter.py: no subclass of surebet.ingestion.adapter.Adapter")
    except (Exception, SystemExit) as exc:
        fail(f"INFO/import/build failed: {type(exc).__name__}")

    # 2. source boundaries (non-test modules of the package)
    for path in sorted(pkg.rglob("*.py")):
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
                 f"(+ .env.example)")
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
            tmod = importlib.import_module(f"surebet.bookmakers.{key}.tests")
            if not callable(getattr(tmod, "run", None)):
                fail("tests.run is not callable")
            rows = recordings(tmod.recorded())
            from surebet.ingestion import testkit
            problems = testkit.recorded_problems(rows)
            if problems:
                fail(f"recorded(): {len(problems)} contract violations (inspect testkit.recorded_problems locally)")
        except Exception as exc:                                # noqa: BLE001
            fail(f"tests.recorded() failed: {type(exc).__name__}")

    # 4. documents: exist, template headings in order, nothing left unfilled
    for name in DOCS:
        path = docs / name
        if not path.exists():
            fail(f"{name} missing")
            continue
        text = path.read_text(encoding="utf-8")
        want, have = headings((TEMPLATES / name).read_text(encoding="utf-8")), headings(text)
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
    cov = docs / "COVERAGE.md"
    if cov.exists() and rows:
        res = run_child([sys.executable, "-m", "surebet.ingestion", "evidence", key],
                        capture_output=True, timeout=600)
        table = [line for line in res.stdout.splitlines() if line.startswith("| ") and not line.startswith("| Záznam")]
        if res.returncode != 0 or not table:
            fail(f"`python -m surebet.ingestion evidence {key}` failed (rc {res.returncode})")
        else:
            if not evidence_matches(res.stdout, cov.read_text(encoding="utf-8")):
                fail("COVERAGE.md: missing, extra or stale evidence rows")
            notes.append(f"evidence rows: {len(table)}")

    # 6. fixtures: nothing credential-like
    fixtures = [p for p in pkg.rglob("*") if p.is_file() and "fixtures" in p.parts]
    for path in fixtures:
        problem = fixture_problem(path)
        if problem:
            fail(f"{path.relative_to(pkg)}: {problem}")
    if not fixtures:
        notes.append("no fixtures/ in the package (fine only if recorded() reads captures from elsewhere in the repo)")

    # 7. Odds Inspector compatibility (references/inspector.md)
    cmd = [sys.executable, str(SKILL / "scripts" / "check_inspector.py"), key, "--root", str(root)]
    if inspector:
        cmd += ["--inspector", str(inspector)]
    res = run_child(cmd, capture_output=True, timeout=900)
    out = (res.stdout + res.stderr).strip()
    if res.returncode != 0:
        site = re.search(r"^FAIL: \w+ in \w+ at line \d+$", res.stdout, re.M)
        detail = site.group(0) if site else "rerun separately in an isolated directory"
        fail(f"check_inspector.py failed (rc {res.returncode}); {detail}")
    elif "NOT PERFORMED" in out:
        ver = docs / "VERIFICATION.md"
        text = ver.read_text(encoding="utf-8") if ver.exists() else ""
        section = text.split(INSPECTOR_SECTION, 1)[1].split("\n## ", 1)[0] if INSPECTOR_SECTION in text else ""
        if "Inspector E2E: NOT PERFORMED" not in section:
            fail("Inspector E2E not performed and VERIFICATION.md „Kompatibilita s inšpektorom kurzov“ does not say "
                 "`Inspector E2E: NOT PERFORMED` with the reason (or pass --inspector <worktree>)")
        notes.append("inspector: contract only, E2E NOT PERFORMED")
    else:
        notes.append("inspector: " + out.splitlines()[-1])

    for n in notes:
        print(f"note: {n}")
    if fails:
        print(f"\nFAIL: {len(fails)} problem(s) in surebet/bookmakers/{key}")
        for f in fails:
            print(f"  - {f}")
        return 1
    print(f"OK: surebet/bookmakers/{key} passes the integration gate")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    target = ap.add_mutually_exclusive_group(required=True)
    target.add_argument("key", nargs="?")
    target.add_argument("--all", action="store_true")
    ap.add_argument("--root", type=Path, default=SKILL.parents[2])
    ap.add_argument("--inspector", type=Path)
    args = ap.parse_args()
    root = args.root.resolve()
    inspector = args.inspector.resolve() if args.inspector else None
    if not (root / "surebet/bookmakers/__init__.py").is_file():
        ap.error("invalid repository root")
    sys.path.insert(0, str(root))
    if args.all:
        from surebet.bookmaker_config import load_source_budgets
        required = {key for key, budget in load_source_budgets().items() if not budget.active_restriction}
        keys = all_keys(root, required)
        passed = 0
        for key in keys:
            cmd = [sys.executable, __file__, key, "--root", str(root)]
            if inspector:
                cmd.extend(["--inspector", str(inspector)])
            result = run_child(cmd, worker=True)
            passed += result.returncode == 0
        print(f"TOTAL {passed}/{len(keys)} passed")
        return int(not keys or passed != len(keys))
    if not re.fullmatch(r"[a-z][a-z0-9_]*", args.key):
        ap.error("invalid package key")
    # Keep the checker's temporary history under the key worker's cleanup even on SIGKILL.
    with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as scratch:
        os.environ.clear()
        os.environ.update(HOME=work, TMPDIR=scratch, PYTHONPATH=str(root), PYTHONDONTWRITEBYTECODE="1",
                          PHASE_B_LIVE_EXECUTION="0", live_enabled="0", PATH=os.defpath)
        os.chdir(work)
        try:
            return check(root, args.key, inspector)
        except (Exception, SystemExit) as exc:
            print(f"FAIL: {args.key}: {type(exc).__name__}")
            return 1


if __name__ == "__main__":
    # SystemExit is caught by the package checks; interruption must unwind the whole chain.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    signal.signal(signal.SIGHUP, signal.default_int_handler)
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
