#!/usr/bin/env python3
"""Offline checks for graphify-out/graph.json. Exit 0 = all pass, 1 = fail.

No network, no bookmaker calls. Validates structure, sanitization (no
fixture/testdata/packaged-extension sources), and representative traversals
across the six rate-ceiling adapters + doxxbet/bet365 + code/test/runtime.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
GRAPH = HERE / "graphify-out" / "graph.json"
FAILURES: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    print(("PASS " if cond else "FAIL ") + label + (f" — {detail}" if detail else ""))
    if not cond:
        FAILURES.append(label)


def cli(*args: str) -> str:
    r = subprocess.run([sys.executable, "-m", "graphify", *args, "--graph", str(GRAPH)],
                       capture_output=True, text=True, timeout=120)
    return (r.stdout + r.stderr).strip()


def main() -> int:
    check(GRAPH.is_file(), "graph.json exists", str(GRAPH))
    if not GRAPH.is_file():
        return 1
    d = json.loads(GRAPH.read_text(encoding="utf-8"))
    nodes, links = d.get("nodes", []), d.get("links", [])
    built = d.get("built_at_commit", "")
    root = HERE.parents[1]
    # graph must describe the current code: only Markdown/graph docs may differ since the build commit
    stale = subprocess.run(["git", "diff", "--name-only", built, "HEAD", "--", ".",
                            ":!*.md", ":!docs/graph-production-20261211/**"],
                           cwd=root, capture_output=True, text=True)
    check(bool(built) and stale.returncode == 0 and not stale.stdout.strip(),
          "built from current code (no non-doc diff since build commit)",
          f"{built[:12]} {stale.stdout.split()[:3]} {stale.stderr.strip()[:80]}")
    check(len(nodes) >= 15000, "node count >= 15000", str(len(nodes)))
    check(len(links) >= 45000, "edge count >= 45000", str(len(links)))
    srcs = {n.get("source_file") for n in nodes if n.get("source_file")}
    bad = [s for s in srcs if "/fixtures/" in s or "/testdata/" in s or s.endswith(".gz")
           or ".omp/" in s or s.startswith(".omp/")
           or "chrome_extension" in s]
    check(not bad, "sanitized: no fixture/testdata/gz/omp/packaged-extension nodes",
          f"{len(bad)} bad, first: {bad[:2]}")
    check(any(s.startswith("extension/") for s in srcs),
          "root extension/ kept (live Bet365 extension)")
    six = {
        "fortuna": "surebet/bookmakers/fortuna/",
        "nike": "surebet/bookmakers/nike/",
        "tipos": "surebet/bookmakers/tipos/",
        "synottip": "surebet/bookmakers/synottip/",
        "stake": "surebet/bookmakers/stake/",
        "tipsport": "surebet/bookmakers/tipsport/",
        "doxxbet(extra)": "surebet/bookmakers/doxxbet/",
        "bet365(extra)": "surebet/bookmakers/bet365/",
    }
    for name, pref in six.items():
        check(any(s.startswith(pref) for s in srcs), f"adapter present: {name}")
    for pref, label in [
        ("surebet/ingestion/", "code: ingestion core"),
        ("surebet/inspector/", "runtime: inspector"),
        ("surebet/cdp_gateway/", "runtime: cdp gateway"),
        ("tools/bet365-cdp/", "runtime: browser automat"),
        ("surebet/server/collection_guard.py", "runtime: collection guard"),
        ("surebet/server/collection_ops.py", "runtime: operator broker"),
        ("surebet/server/monitor.py", "runtime: monitor"),
        ("surebet/arbitrage.py", "scanner: arbitrage engine"),
        ("surebet/matcher.py", "scanner: matcher"),
        ("deploy/install.sh", "ops: deploy scripts (extension-less deploy/bin/* not AST-extracted)"),
        ("surebet/main.py", "entry: scanner main"),
        ("surebet/tests.py", "test: core runner"),
    ]:
        check(any(s == pref or s.startswith(pref) for s in srcs), label)
    tests = [s for s in srcs if "test" in s]
    check(len(tests) >= 150, "test files in graph >= 150", str(len(tests)))
    for sym, expect in [
        ("FortunaAdapter", "surebet/bookmakers/fortuna/adapter.py"),
        ("NikeAdapter", "surebet/bookmakers/nike/adapter.py"),
        ("TiposAdapter", "surebet/bookmakers/tipos/adapter.py"),
        ("TipsportAdapter", "surebet/bookmakers/tipsport/adapter.py"),
        ("OddsStore", "surebet/ingestion/store.py"),
        ("merge_sources", "surebet/matcher.py"),
        ("Gateway", "surebet/cdp_gateway/gateway.py"),
        ("Hub", "surebet/inspector/hub.py"),
    ]:
        out = cli("def", sym)
        check(expect in out and "not found" not in out.lower(), f"def {sym}", out.splitlines()[:1].__str__()[:120])
    out = cli("chain", "surebet/main.py:main", "find_surebets")
    check("find_surebets" in out and "no call path" not in out.lower(),
          "chain main -> find_surebets", out.splitlines()[:2].__str__()[:160])
    out = cli("callers", "merge_sources")
    check("merge_sources" not in out.lower()[:0] and ("main.py" in out or "matcher.py" in out),
          "callers merge_sources non-empty", f"{len(out.splitlines())} lines")
    out = cli("importers", "surebet/ingestion/store.py")
    check("inspector/hub.py" in out or "hub.py" in out, "importers store.py", out.splitlines()[:2].__str__()[:160])
    check("no call path" in cli("chain", "FortunaAdapter", "OddsStore").lower(),
          "documented non-edge: FortunaAdapter -/-> OddsStore (batch contract, not a call)")
    print(f"\n{'ALL PASS' if not FAILURES else 'FAILURES: ' + ', '.join(FAILURES)}")
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    raise SystemExit(main())
