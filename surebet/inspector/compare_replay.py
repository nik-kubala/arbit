"""Ohraničené offline porovnanie A/B nad uloženými snímkami – náhrada nepretržitého porovnania, keď naň server
nemá kapacitu (docs/arb-profile-comparison.md).

    python -m surebet.inspector.compare_replay capture --export http://127.0.0.1:8770 --export http://127.0.0.1:8780 \\
        --registry /var/lib/surebet-server/identity/match_registry.sqlite3 --out /tmp/arb-capture-$(date +%s) [--max-mb 1024]
    python -m surebet.inspector.compare_replay run --capture DIR [--capture DIR ...] [--a current] [--b c5cc0ed]
        [--b-set min_confidence=90] [--profiles match_profiles.json] [--min-profit -3] [--max-captures 5]
        [--max-seconds 1800] [--out report.json]

`capture` číta iba lokálne exporty /odds/v1 (žiadna požiadavka na stávkovky) a kópiu registra identít.
`run` každú snímku servíruje na loopbacku, načíta ju do vlastného Hubu s hodinami snímky a spustí dráhy A a B
nad tým istým vstupom (rovnaký kód ako Inspector). Nič nezapisuje do produkčných súborov ani registra.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import requests

from .. import config, match_profiles
from ..ingestion.wire import TOKEN_HEADER

MAX_CAPTURES = 5
MAX_SECONDS = 1800.0
MAX_MB = 1024.0


def _value(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return text


def _params(preset: str, overrides: list[str]) -> tuple[str, dict]:
    name, params = match_profiles.PRESETS[preset]
    params = dict(params)
    for item in overrides:
        key, _, value = item.partition("=")
        params[key] = _value(value)
    return (name if not overrides else f"{name} + {', '.join(overrides)}"), match_profiles.normalize(params)


# ---------------------------------------------------------------------------------------------- capture


def capture(exports: list[str], registry: str, out: str, token: str, max_mb: float = MAX_MB) -> dict:
    target = Path(out)
    target.mkdir(parents=True, exist_ok=False)
    limit, total = max_mb * 1024**2, 0
    headers = {TOKEN_HEADER: token} if token else {}
    try:
        (target / "at_start").write_text(f"{time.time():.6f}")
        for base in exports:
            port = urlparse(base).port or 80
            sources = requests.get(base.rstrip("/") + "/odds/v1/sources", headers=headers, timeout=20)
            sources.raise_for_status()
            for item in sources.json():
                bk, src = item["bookmaker"], item["source"]
                r = requests.get(base.rstrip("/") + "/odds/v1/changes", headers=headers, timeout=120,
                                 params={"bookmaker": bk, "source": src, "epoch": "", "after": ""})
                r.raise_for_status()
                total += len(r.content)
                if total > limit:
                    raise ValueError(f"snímka presiahla limit {max_mb:g} MB")
                (target / f"changes-{port}-{bk}-{src}.json").write_bytes(r.content)
        (target / "at_end").write_text(f"{time.time():.6f}")
        src_db = sqlite3.connect(f"file:{registry}?mode=ro", uri=True)
        dst_db = sqlite3.connect(target / "match_registry.sqlite3")
        try:
            src_db.backup(dst_db)
        finally:
            src_db.close()
            dst_db.close()
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return {"out": str(target), "bytes": total, "files": len(list(target.glob("changes-*.json")))}


# ---------------------------------------------------------------------------------------------- replay


class _OfflineGuard:
    """Offline beh si zdroje stráži sám (ohraničený počet snímok a čas); tieň sa nikdy nevynechá."""
    paused = None

    def decide(self, now, lag_a, max_share, since):
        return True, None, None

    def note_run(self, now, cpu):
        pass

    def view(self):
        return {"offline": True}


@contextmanager
def _serve(cap: Path):
    files = {}
    for f in cap.glob("changes-*.json"):
        _, _port, bk, src = f.stem.split("-", 3)
        files[(bk, src)] = f

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query, keep_blank_values=True).items()}
            if u.path == "/odds/v1/sources":
                body = json.dumps([{"bookmaker": b, "source": s} for b, s in files]).encode()
            elif u.path == "/odds/v1/changes" and (q.get("bookmaker"), q.get("source")) in files:
                body = files[(q["bookmaker"], q["source"])].read_bytes()
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", files
    finally:
        srv.shutdown()
        srv.server_close()


def replay_one(cap: Path, a: tuple[str, dict], b: tuple[str, dict], min_profit: float | None,
               stake: float | None) -> dict:
    from .arb import ArbSearch
    from .hub import Endpoint, Hub

    now = float((cap / "at_end").read_text())
    with tempfile.TemporaryDirectory(prefix="arb-replay-") as tmp:
        registry = os.path.join(tmp, "match_registry.sqlite3")
        shutil.copyfile(cap / "match_registry.sqlite3", registry)
        with _serve(cap) as (url, files), patch.object(config, "MATCH_STORE_FILE", registry):
            at = {pair: json.loads(f.read_bytes()).get("at", now) for pair, f in files.items()}
            cur = [now]
            clock = lambda: cur[0]  # noqa: E731
            hub = Hub([Endpoint(url, "--export", "")], {}, clock=clock, timeout=300,
                      history_dir=os.path.join(tmp, "history"), min_free_mb=0)
            started = time.perf_counter()
            try:
                for ep in hub.endpoints:
                    for pair in hub._list(ep) or ():
                        cur[0] = at[pair]          # hodiny producenta tejto dávky: žiadny posun pri prehrávaní
                        hub._pull(ep, pair)
                cur[0] = now
                ingest = time.perf_counter() - started
                store = match_profiles.ProfileStore(None, clock)
                store.state = dict(store.state, production=match_profiles.make_profile(a[0], a[1]),
                                   shadow=match_profiles.make_profile(b[0], b[1]),
                                   compare={"enabled": True, "max_cpu_share": 1.0})
                arb = ArbSearch(hub, clock, profiles=store, guard=_OfflineGuard())
                arb.params = {"min_profit": min_profit, "stake": stake or config.TOTAL_STAKE}
                arb.run_once()
                st = arb.state()
            finally:
                hub.close()
    view = st["comparison"]
    cmp = view["comparison"]
    return {"capture": cap.name, "at": now, "ingest_sec": round(ingest, 2),
            "events": st["counts"].get("events"),
            "lanes": {k: {key: v[key] for key in ("seconds", "cpu", "last", "distinct", "rejections", "decisions",
                                                  "labels")} for k, v in view["lanes"].items()},
            "comparison": {"opportunities": cmp["opportunities"], "matches": cmp["matches"], "causes": cmp["causes"],
                           "items": {k: v[:20] for k, v in cmp["items"].items()}}}


def aggregate(results: list[dict]) -> dict:
    done = [r for r in results if "lanes" in r]
    out = {"captures": len(results), "replayed": len(done), "opportunities": {}, "matches": {}, "causes": {},
           "labels": {}, "seconds": {}}
    for kind in ("opportunities", "matches"):
        for key in ("both", "only_a", "only_b"):
            out[kind][key] = sum(r["comparison"][kind][key] for r in done)
    for r in done:
        for kind, causes in r["comparison"]["causes"].items():
            for cause, n in causes.items():
                out["causes"].setdefault(kind, {})[cause] = out["causes"].get(kind, {}).get(cause, 0) + n
        for lane, v in r["lanes"].items():
            out["seconds"].setdefault(lane, []).append(v["seconds"]["last"])
            for scope in ("all", "independent"):
                for cls in ("verified", "diagnostic"):
                    acc = out["labels"].setdefault(lane, {}).setdefault(scope, {}).setdefault(cls, {"tp": 0, "fp": 0})
                    acc["tp"] += v["labels"][scope][cls]["tp"]
                    acc["fp"] += v["labels"][scope][cls]["fp"]
                acc = out["labels"][lane][scope].setdefault("recall", {"matched": 0, "positives": 0})
                acc["matched"] += v["labels"][scope]["all"]["matched"]
                acc["positives"] += v["labels"][scope]["all"]["positives"]
    for lane in out["labels"].values():
        for scope in lane.values():
            for cls in ("verified", "diagnostic"):
                tp, fp = scope[cls]["tp"], scope[cls]["fp"]
                scope[cls]["precision"] = round(tp / (tp + fp), 4) if tp + fp else None
            rc = scope["recall"]
            rc["recall"] = round(rc["matched"] / rc["positives"], 4) if rc["positives"] else None
    return out


def run(captures: list[str], a, b, min_profit, stake, max_captures: int, max_seconds: float) -> dict:
    deadline = time.monotonic() + max_seconds
    results = []
    for i, cap in enumerate(captures):
        if i >= max_captures:
            results.append({"capture": Path(cap).name, "skipped": f"nad limit {max_captures} snímok"})
        elif time.monotonic() > deadline:
            results.append({"capture": Path(cap).name, "skipped": f"nad časový limit {max_seconds:g} s"})
        else:
            results.append(replay_one(Path(cap), a, b, min_profit, stake))
    return {"profiles": {"A": {"name": a[0], "params": a[1]}, "B": {"name": b[0], "params": b[1]}},
            "results": results, "summary": aggregate(results)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m surebet.inspector.compare_replay", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    cp = sub.add_parser("capture")
    cp.add_argument("--export", action="append", required=True)
    cp.add_argument("--registry", required=True)
    cp.add_argument("--out", required=True)
    cp.add_argument("--max-mb", type=float, default=MAX_MB)
    rp = sub.add_parser("run")
    rp.add_argument("--capture", action="append", required=True)
    rp.add_argument("--a", default="current", choices=sorted(match_profiles.PRESETS))
    rp.add_argument("--b", default="current", choices=sorted(match_profiles.PRESETS))
    rp.add_argument("--a-set", action="append", default=[], metavar="PARAM=HODNOTA")
    rp.add_argument("--b-set", action="append", default=[], metavar="PARAM=HODNOTA")
    rp.add_argument("--profiles", help="súbor profilov (produkcia = A, tieň = B); má prednosť pred --a/--b")
    rp.add_argument("--min-profit", type=float, default=None)
    rp.add_argument("--stake", type=float, default=None)
    rp.add_argument("--max-captures", type=int, default=MAX_CAPTURES)
    rp.add_argument("--max-seconds", type=float, default=MAX_SECONDS)
    rp.add_argument("--out")
    args = ap.parse_args(argv)
    if args.cmd == "capture":
        print(json.dumps(capture(args.export, args.registry, args.out, config.INGEST_REMOTE_TOKEN, args.max_mb)))
        return 0
    if args.profiles:
        state = match_profiles.validate_state(json.loads(Path(args.profiles).read_text(encoding="utf-8")))
        a = (state["production"]["name"], state["production"]["params"])
        b = (state["shadow"]["name"], state["shadow"]["params"])
    else:
        a, b = _params(args.a, args.a_set), _params(args.b, args.b_set)
    report = run(args.capture, a, b, args.min_profit, args.stake, args.max_captures, args.max_seconds)
    text = json.dumps(report, ensure_ascii=False, indent=1, default=str)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(json.dumps(report["summary"], ensure_ascii=False, default=str))
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
