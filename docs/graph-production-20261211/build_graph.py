#!/usr/bin/env python3
"""Sanitized, code-only Graphify build for the canonical production tree.

Deterministic and offline: AST extraction only (no LLM, no network, no paid
calls). Fixtures, runtime data, packaged extension copies and this docs
directory are excluded so recorded payloads never enter the graph. The CLI
`graphify update . --code-only` is the stock equivalent; this script pins the
exact excludes, writes the committed build config, and prints counts.

Usage (from repo root, interpreter that has graphify installed):
    <graphify-python> docs/graph-production-20261211/build_graph.py
Find that interpreter via the shebang of `graphify` on PATH.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OUT = HERE / "graphify-out"
# Keep every graphify side-effect inside docs/graph-production-20261211/.
os.environ["GRAPHIFY_OUT"] = str(OUT)

EXCLUDES = [
    "**/fixtures/**",
    "**/testdata/**",
    "*.gz",
    "surebet-scanner-affiliate-updated.zip",
    ".omp/**",
    "surebet/tipsport_feed/chrome_extension/**",
    "surebet/bookmakers/bet365/chrome_extension/**",
    "surebet/fortuna_feed/chrome_extension/**",
    "tools/bet365-cdp/shots/**",
    "graphify-out/**",
    "docs/graph-production-20261209/**",
    "docs/graph-production-20261211/**",
]
# Only files that produce AST nodes; md/html/json outside code files are
# deliberately not semantically extracted (code-only, see README).
CODE_SUFFIXES = {".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".sh", ".css", ".json"}


def main() -> int:
    from graphify.build import build_from_json
    from graphify.cluster import cluster, score_all
    from graphify.detect import detect
    from graphify.diagnostics import diagnose_extraction, format_diagnostic_report
    from graphify.export import to_json
    from graphify.extract import collect_files, extract
    from graphify.report import generate

    OUT.mkdir(parents=True, exist_ok=True)
    hd = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT,
                        capture_output=True, text=True, check=True)
    commit = hd.stdout.strip()

    # Persist excludes so a later stock `graphify update .` honours them.
    (OUT / ".graphify_build.json").write_text(
        json.dumps({"excludes": EXCLUDES, "gitignore": True}, indent=2), encoding="utf-8")

    det = detect(ROOT, extra_excludes=EXCLUDES)
    files = det.get("all_files") or det.get("files", {})
    code_files: list[Path] = []
    for f in files.get("code", []):
        p = Path(f)
        code_files.extend(collect_files(p) if p.is_dir() else [p])
    code_files = [p for p in code_files if p.suffix.lower() in CODE_SUFFIXES]

    result = extract(code_files, cache_root=ROOT, root=ROOT)
    (OUT / ".graphify_extract.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")

    G = build_from_json(result, root=str(ROOT), directed=False)
    if G.number_of_nodes() == 0:
        print("ERROR: empty graph", file=sys.stderr)
        return 1
    communities = cluster(G)
    cohesion = score_all(G, communities)
    labels = {cid: "Community " + str(cid) for cid in communities}
    from graphify.analyze import god_nodes, suggest_questions, surprising_connections
    gods = god_nodes(G)
    surprises = surprising_connections(G, communities)
    questions = suggest_questions(G, communities, labels)
    # force=True: a fresh sanitized build may legitimately be smaller than
    # any stale root graphify-out/graph.json; never refuse the shrink.
    if not to_json(G, communities, str(OUT / "graph.json"), force=True,
                   built_at_commit=commit):
        print("ERROR: to_json refused", file=sys.stderr)
        return 1
    report = generate(G, communities, cohesion, labels, gods, surprises, det,
                      {"input": 0, "output": 0}, str(ROOT),
                      suggested_questions=questions, built_at_commit=commit)
    (OUT / "GRAPH_REPORT.md").write_text(report, encoding="utf-8")
    (OUT / ".graphify_analysis.json").write_text(json.dumps({
        "communities": {str(k): v for k, v in communities.items()},
        "cohesion": {str(k): v for k, v in cohesion.items()},
        "gods": gods, "surprises": surprises, "questions": questions,
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    (OUT / ".graphify_labels.json").write_text(
        json.dumps({str(k): v for k, v in labels.items()}, ensure_ascii=False), encoding="utf-8")
    (OUT / "cost.json").write_text(json.dumps({
        "runs": [], "total_input_tokens": 0, "total_output_tokens": 0,
        "note": "code-only AST build; no LLM tokens",
    }, indent=2), encoding="utf-8")

    summary = diagnose_extraction(result, directed=False, root=str(ROOT))
    print(format_diagnostic_report(summary))
    flags = [f"{summary[k]} {label}" for k, label in (
        ("dangling_endpoint_edges", "dangling-endpoint edges"),
        ("missing_endpoint_edges", "missing-endpoint edges"),
        ("self_loop_edges", "self-loop edges"),
        ("directed_same_endpoint_collapsed_edges", "collapsed (directed) edges"),
        ("undirected_same_endpoint_collapsed_edges", "collapsed (undirected) edges"),
    ) if summary.get(k, 0)]
    print("GRAPH HEALTH WARNING: " + "; ".join(flags) if flags else "Graph health: OK")
    ncode = len(code_files)
    print(f"Graph: {G.number_of_nodes()} nodes, {G.number_of_edges()} edges, "
          f"{len(communities)} communities, {ncode} code files, commit {commit}")
    # Drop the large extraction sidecar; graph.json is the deliverable.
    (OUT / ".graphify_extract.json").unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
