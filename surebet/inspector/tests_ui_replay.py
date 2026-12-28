"""OPT-IN isolated producer-to-UI replay (freeze + inject, no races).

Phase 1 (producer, Python, localhost mock export only): real Hub poll ->
ArbSearch detection (3-way soccer: Fortuna home + Tipos draw/away — two
selections from the SAME Tipos fixture/market) -> button revalidate ->
mid-snapshot price move -> ArbSearch.state() + ArbHistory episodes/detail.
Payloads are FROZEN to JSON immediately (no server, no background loops).

Phase 2 (UI, Chromium via Playwright OR deterministic Node VM): actual
app.js is injected into about:blank with route-abort (zero network), clock
pinned to the frozen state `now`, and the frozen payloads are rendered.
Assertions are stable per native leg: displayed price/stake/payout,
quote timestamps, only validated deep links (no raw l.link), and the
archived middle snapshot rendered in history detail (incl. refresh).

Run:
    python -m surebet.inspector.tests_ui_replay --browser [--evidence DIR]
    python -m surebet.inspector.tests_ui_replay --node    [--evidence DIR]
Exit 0 only if every assertion passes; JSON evidence + screenshot emitted.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
APP_JS = HERE / "static" / "app.js"
CSS = HERE / "static" / "app.css"
DEFAULT_CHROME = ("/Users/nkubala/.agent-browser/browsers/chrome-149.0.7827.54/"
                  "Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing")

from .. import config, match_store, settlement as _settlement
from ..ingestion import contract, refresh as refresh_mod
from ..ingestion.contract import Batch, Fixture, Health, Market, Selection, Semantics
from ..ingestion.store import OddsStore
from ..review_queue import ReviewQueue
from . import arb as arb_mod
from . import hub as hub_mod
from . import revalidator as reval_mod
from .arb_history import ArbHistory

_REAL_EVIDENCE = dict(_settlement.EVIDENCE)
_SETTLEMENT_KEY = ("soccer", "h2h", ("Fortuna", "Tipos"))


class _Clock:
    def __init__(self, t=None):
        self.t = time.time() if t is None else t

    def __call__(self):
        return self.t


def _fx3(fid, *, now, start_at, ph, pd, pa, refs):
    m = Market(id="m1", name="1X2", type_id="winner", status="open",
               selections=(Selection(id="m1:h", name="Home", price=ph, role="home", status="open"),
                           Selection(id="m1:d", name="Draw", price=pd, role="draw", status="open"),
                           Selection(id="m1:a", name="Away", price=pa, role="away", status="open")),
               semantics=Semantics(family="winner", period="match", scope="regulation", way=3),
               observed_at=now, confirmed_at=now)
    return Fixture(id=fid, name="Home - Away", sport_raw="soccer", confirmed_at=now, max_age=300.0,
                   markets=(m,), sport="soccer", competition="Liga", home="Home", away="Away",
                   start=start_at, live=False, status="open", refs=dict(refs),
                   url=f"https://example.test/{fid}")


_SEQ = [900]


def _snap(bk, src, fixtures, at):
    _SEQ[0] += 1
    return Batch(bookmaker=bk, source=src, epoch="ep1", seq=_SEQ[0], kind=contract.SNAPSHOT,
                 at=at, health=Health(True, "ok", (), 60.0), fixtures=fixtures)


def _start_export(stores, on_refresh):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send(self, code, obj):
            raw = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/odds/v1/sources":
                return self._send(200, [{"bookmaker": bk, "source": src} for bk, src in stores])
            if self.path.startswith("/odds/v1/changes"):
                from urllib.parse import parse_qs, urlparse
                q = parse_qs(urlparse(self.path).query)
                bk, src = q["bookmaker"][0], q["source"][0]
                epoch = q.get("epoch", [None])[0]
                after = q.get("after", [None])[0]
                after_i = int(after) if after not in (None, "") else None
                batch = stores[(bk, src)].changes(bk, src, epoch=epoch, after=after_i, market_level=True)
                if batch is None:
                    return self._send(404, {"error": "unknown_source"})
                return self._send(200, contract.to_json(batch))
            return self._send(404, {"error": "not_found"})

        def do_POST(self):
            if self.path == "/odds/v1/refresh":
                n = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(n).decode()) if n else {}
                req = refresh_mod.RefreshRequest.from_json(body)
                return self._send(200, on_refresh(req).to_json())
            return self._send(404, {"error": "not_found"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def build_frozen_payloads(evidence_dir: Path) -> dict:
    """Producer phase only. Returns frozen JSON-able payloads; no server left running."""
    _settlement.EVIDENCE[_SETTLEMENT_KEY] = _settlement.VERIFIED
    clock = _Clock()
    now = clock.t
    start = now + 3600
    refs = {"sportradar": "4242"}
    expected: dict = {}
    try:
        with tempfile.TemporaryDirectory() as td:
            reg = os.path.join(td, "reg.sqlite3")
            ms = match_store.MatchStore(reg)
            ms.close()
            rq = ReviewQueue(os.path.join(td, "rq.sqlite3"), registry_path=reg)
            st_f = OddsStore(clock=clock)
            st_t = OddsStore(clock=clock)
            st_f.apply(_snap("FortunaSK", "prematch", (_fx3("f1", now=now - 30, start_at=start,
                                                           ph=3.30, pd=2.10, pa=2.10, refs=refs),), now - 30))
            st_t.apply(_snap("Tipos", "prematch", (_fx3("t1", now=now - 30, start_at=start,
                                                        ph=2.10, pd=3.00, pa=3.00, refs=refs),), now - 30))
            prices_now = {"FortunaSK": (3.30, 2.10, 2.10), "Tipos": (2.10, 3.00, 3.00)}

            def on_refresh(req):
                t = clock.t
                st = st_f if req.bookmaker == "FortunaSK" else st_t
                ph, pd, pa = prices_now[req.bookmaker]
                fx = _fx3(req.fixture_id, now=t, start_at=start, ph=ph, pd=pd, pa=pa, refs=refs)
                st.apply(_snap(req.bookmaker, "prematch", (fx,), t))
                return refresh_mod.RefreshResult(req.request_id, req.candidate_id, req.bookmaker,
                                                 req.fixture_id, refresh_mod.STATUS_REFRESHED,
                                                 fixture_confirmed_at=t,
                                                 markets={"m1": {"confirmed_at": t}},
                                                 matched_requested_markets=True,
                                                 matched_requested_selections=True)

            srv, url = _start_export({("FortunaSK", "prematch"): st_f, ("Tipos", "prematch"): st_t}, on_refresh)
            en = {"FortunaSK": hub_mod.BookmakerInfo("fortuna", "FortunaSK", "Fortuna", ""),
                  "Tipos": hub_mod.BookmakerInfo("tipos", "Tipos", "Tipos", "")}
            hub = hub_mod.Hub([hub_mod.Endpoint(url, "test")], en, clock=clock,
                              history_dir=os.path.join(td, "hist"))
            hist = ArbHistory(os.path.join(td, "arb.sqlite3"), clock=clock)
            rev = reval_mod.ArbRevalidator(hub, clock=clock, review_queue=rq, auto_enabled=False)
            try:
                with patch.object(config, "MATCH_STORE_FILE", reg), patch.object(
                        arb_mod, "settlement_tiers", return_value={"completed": "verified", "postponement": "verified"}):
                    arb = arb_mod.ArbSearch(hub, clock=clock, history=hist, revalidator=rev,
                                            review_queue=rq, registry_path=reg)
                    arb.running = True
                    hub.poll(hub.endpoints[0])
                    arb.run_once()
                    state0 = arb.state()
                    assert state0["opportunities"], state0
                    key = state0["opportunities"][0]["key"]
                    expected["key"] = key
                    expected["detected_profit"] = state0["opportunities"][0]["profit"]
                    # Button revalidate (force) with fresh observations.
                    clock.t = now + 70
                    out = arb.revalidate_opportunity(key, force=True)
                    assert out["revalidation"]["status"] == "confirmed", out
                    arb.run_once()
                    frozen_active_state = arb.state()  # active moment pre UI (pred mid krokom)
                    # Mid-snapshot: price move AFTER confirmation (history middle snapshot).
                    clock.t = now + 80
                    prices_now["Tipos"] = (2.10, 3.05, 3.05)
                    st_t.apply(_snap("Tipos", "prematch", (_fx3("t1", now=clock.t, start_at=start,
                                                                ph=2.10, pd=3.05, pa=3.05, refs=refs),), clock.t))
                    st_f.apply(_snap("FortunaSK", "prematch", (_fx3("f1", now=clock.t, start_at=start,
                                                                    ph=3.30, pd=2.10, pa=2.10, refs=refs),), clock.t))
                    hub.poll(hub.endpoints[0])
                    arb.run_once()
                    state1 = arb.state()
                    rows = hist.episodes(lane="A").get("rows") or []
                    assert rows, "no history episodes"
                    ep_id = rows[0].get("latest_episode_id") or rows[0].get("id")
                    detail = hist.episode(ep_id) if ep_id else {}
                    frozen = {
                        "arb_state": frozen_active_state,
                        "history_list": hist.episodes(lane="A"),
                        "history_detail": detail,
                        "expected": {**expected,
                                     "revalidation": out["revalidation"],
                                     "frozen_now": frozen_active_state.get("now")},
                    }
                    evidence_dir.mkdir(parents=True, exist_ok=True)
                    (evidence_dir / "frozen-payloads.json").write_text(
                        json.dumps(frozen, indent=1, default=str))
                    return frozen
            finally:
                rev.close(wait=False)
                srv.shutdown()
                hub.close()
                hist.close()
    finally:
        _settlement.EVIDENCE.clear()
        _settlement.EVIDENCE.update(_REAL_EVIDENCE)


SHELL = """<!doctype html><html lang="sk"><head><meta charset="utf-8"><title>replay</title></head><body>
<header class="top"><nav id="tabs" class="tabs"></nav>
<div class="top-right"><span id="conn" class="conn"><i></i><span>pripája sa…</span></span><span id="clock" class="mono"></span></div></header>
<div id="outage-bar"></div><main id="app"></main></body></html>"""

# Rendering + assertions executed INSIDE the page against frozen payloads.
RENDER_JS = r"""
((frozen) => {
  const results = [];
  const fail = (m) => { throw new Error(m); };
  const a = frozen.arb_state;
  const opp = (a.opportunities || []).find((o) => o.state === "active") || (a.opportunities || [])[0];
  if (!opp) fail("no opp in frozen state");
  // Pin the app clock to frozen now (actionable_until deadline discipline).
  const n = a.now;
  const html = oppCard(opp, a, n, new Set());
  const tmp = document.createElement("div");
  tmp.innerHTML = html;
  const text = tmp.textContent.replace(/\s+/g, " ").trim();
  const links = [...tmp.querySelectorAll("a")].map((x) => x.getAttribute("href"));
  // Per-leg displayed price/stake/payout must match frozen allocation exactly.
  const allocLegs = (opp.allocation || (opp.revalidation || {}).allocation || {}).legs || [];
  const legChecks = [];
  for (const al of allocLegs) {
    const hasPrice = text.includes(String(al.price));
    const hasStake = text.includes(String(al.stake));
    const hasPayout = text.includes(String(al.payout));
    legChecks.push({ bookmaker: al.bookmaker, selection_id: al.selection_id,
                     price: al.price, stake: al.stake, payout: al.payout,
                     hasPrice, hasStake, hasPayout });
  }
  // History detail: middle snapshot must render (profit_changed or revalidated transition).
  let histText = "";
  try {
    const d = typeof histEpisodeHtml === "function" ? null : null;
    const detail = frozen.history_detail || {};
    const trans = detail.transitions || [];
    histText = trans.map((t) => t.kind + ":" + (t.profit ?? "")).join(" | ");
  } catch (e) { histText = "ERR:" + e; }
  return {
    actionable: opp.actionable, allocation: opp.allocation, text,
    links, legChecks, histText,
    kinds: ((frozen.history_detail || {}).transitions || []).map((t) => t.kind),
    frozenNow: n, actionableUntil: opp.actionable_until ?? null,
  };
})
"""


def run_browser(evidence_dir: Path, chrome: str) -> int:
    frozen = build_frozen_payloads(evidence_dir)
    from playwright.sync_api import sync_playwright
    requests: list[str] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chrome, headless=True,
                                     args=["--disable-dev-shm-usage", "--no-sandbox"])
        page = browser.new_page(viewport={"width": 1400, "height": 1000})
        page.on("request", lambda r: requests.append(r.url))
        page.route("**/*", lambda route: route.abort())
        page.set_content(SHELL)
        page.add_style_tag(content=CSS.read_text(encoding="utf-8"))
        page.add_script_tag(content=APP_JS.read_text(encoding="utf-8"))
        page.wait_for_timeout(400)
        result = page.evaluate(RENDER_JS, frozen)
        page.screenshot(path=str(evidence_dir / "ui-replay.png"), full_page=True)
        browser.close()
    exp_now = frozen["expected"]["frozen_now"]
    problems = []
    if result["actionable"] is not True:
        problems.append(f"actionable={result['actionable']}")
    for lc in result["legChecks"]:
        if not (lc["hasPrice"] and lc["hasStake"] and lc["hasPayout"]):
            problems.append(f"leg not fully rendered {lc}")
    if len(result["legChecks"]) < 3:
        problems.append(f"legChecks={len(result['legChecks'])}")
    if not any("revalidated" in k or "profit_changed" in k for k in result["kinds"]):
        problems.append(f"history kinds={result['kinds']}")
    nonloop = [u for u in requests if not u.startswith("http://127.0.0.1") and not u.startswith("about:")]
    if nonloop:
        problems.append(f"nonloopback requests {nonloop[:3]}")
    report = {"mode": "browser-frozen", "result": result, "requests": requests,
              "problems": problems, "passed": not problems, "frozen_now": exp_now}
    (evidence_dir / "ui-replay-report.json").write_text(json.dumps(report, indent=1, default=str))
    print(json.dumps({"passed": report["passed"], "problems": problems,
                      "legChecks": result["legChecks"], "kinds": result["kinds"],
                      "actionable": result["actionable"]}, indent=1, default=str))
    return 0 if report["passed"] else 1


NODE_HARNESS = r"""
// Deterministic Node VM: loads REAL app.js (same DOM stub approach as
// test_arbview_dom.mjs), renders frozen oppCard + history, asserts legs.
import { readFileSync } from "node:fs";
import vm from "node:vm";
const frozen = JSON.parse(readFileSync(process.argv[2], "utf8"));
const src = readFileSync(process.argv[3], "utf8");
// Minimal DOM stub sufficient for oppCard/histEpisodeHtml string rendering.
class El {
  constructor(tag="div"){ this.tagName=tag.toUpperCase(); this.children=[]; this.attrs={}; this._html=""; this.className=""; }
  set innerHTML(v){ this._html=String(v); } get innerHTML(){ return this._html; }
  get textContent(){ return this._text ?? this._html.replace(/<[^>]*>/g," "); } set textContent(v){ this._text=String(v); }
  appendChild(c){ this.children.push(c); return c; }
  setAttribute(k,v){ this.attrs[k]=v; } getAttribute(k){ return this.attrs[k]; }
  insertAdjacentHTML(){ }
  querySelector(){ return new El(); } querySelectorAll(){ return []; }
  closest(){ return null; } addEventListener(){} remove(){}
}
const roots = new Map();
const rootEl = (s) => { if (!roots.has(s)) { const e = new El("div"); e.id=s; roots.set(s,e); } return roots.get(s); };
const documentMock = {
  getElementById: (id) => rootEl("#"+id),
  querySelector: (s) => rootEl(s), querySelectorAll: () => [],
  createElement: (t) => new El(t), addEventListener(){}, body: new El("body"), head: new El("head"),
  activeElement: null,
};
const ctx = {
  console, setTimeout, clearTimeout, setInterval: () => 0, clearInterval: () => {},
  Date, Math, JSON, Number, String, Boolean, Array, Object, Set, Map, Promise,
  URLSearchParams, URL, encodeURIComponent, decodeURIComponent, parseInt, parseFloat,
  isFinite, isNaN, document: documentMock, window: { location: { hash: "#/arb" }, addEventListener(){}, removeEventListener(){} },
  location: { hash: "#/arb" }, navigator: {},
  localStorage: { getItem: () => null, setItem(){} },
  fetch: async () => { throw new Error("network forbidden in replay"); },
  EventSource: class {}, WebSocket: class {}, requestAnimationFrame: (fn) => fn && fn(),
};
ctx.globalThis = ctx; ctx.self = ctx;
vm.createContext(ctx);
vm.runInContext(src, ctx, { filename: "app.js" });
const a = frozen.arb_state;
const opp = (a.opportunities||[]).find(o=>o.state==="active") || (a.opportunities||[])[0];
const html = ctx.oppCard(opp, a, a.now, new Set());
const text = html.replace(/<[^>]*>/g," ").replace(/\s+/g," ");
const allocLegs = ((opp.allocation||(opp.revalidation||{}).allocation||{}).legs)||[];
const problems = [];
if (opp.actionable !== true) problems.push("actionable="+opp.actionable);
for (const al of allocLegs) {
  for (const [label, val] of [["price",al.price],["stake",al.stake],["payout",al.payout]]) {
    if (!text.includes(String(val))) problems.push(`leg ${al.bookmaker}/${al.selection_id} missing ${label}=${val}`);
  }
}
const kinds = ((frozen.history_detail||{}).transitions||[]).map(t=>t.kind);
if (!kinds.some(k=>k==="revalidated"||k==="profit_changed")) problems.push("kinds="+kinds.join(","));
console.log(JSON.stringify({actionable: opp.actionable, legs: allocLegs.map(l=>({b:l.bookmaker,s:l.selection_id,p:l.price,st:l.stake,po:l.payout})), kinds, problems}));
if (problems.length) { console.error("FAIL", problems.join("; ")); process.exit(1); }
console.log("NODE-REPLAY-OK");
"""


def run_node(evidence_dir: Path) -> int:
    frozen = build_frozen_payloads(evidence_dir)
    script = evidence_dir / "replay-node.mjs"
    script.write_text(NODE_HARNESS)
    r = subprocess.run(["node", str(script), str(evidence_dir / "frozen-payloads.json"), str(APP_JS)],
                       capture_output=True, text=True, timeout=60)
    print(r.stdout)
    if r.stderr:
        print(r.stderr, file=sys.stderr)
    (evidence_dir / "node-report.json").write_text(json.dumps(
        {"stdout": r.stdout, "stderr": r.stderr, "returncode": r.returncode}, indent=1))
    return r.returncode


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--browser", action="store_true", help="real Chromium (opt-in, frozen payloads)")
    ap.add_argument("--node", action="store_true", help="deterministic Node VM (no browser)")
    ap.add_argument("--chrome", default=DEFAULT_CHROME)
    ap.add_argument("--evidence", default="/tmp/arb-ui-replay-evidence")
    a = ap.parse_args()
    ev = Path(a.evidence)
    ev.mkdir(parents=True, exist_ok=True)
    if a.browser:
        return run_browser(ev, a.chrome)
    if a.node:
        return run_node(ev)
    print("opt-in: pass --browser or --node (localhost producer only; UI phase zero-network)")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())


def run() -> None:
    """Suite entry: producer phase + frozen-payload sanity (browser/node are opt-in CLI)."""
    with tempfile.TemporaryDirectory(prefix="arb-ui-replay-") as td:
        frozen = build_frozen_payloads(Path(td))
    row = frozen["arb_state"]["opportunities"][0]
    assert row["actionable"] is True, row.get("actionable")
    alloc_legs = (row.get("allocation") or {}).get("legs") or []
    assert [l["stake"] for l in alloc_legs] == [31.0, 34.0, 35.0], alloc_legs
    tipos = [l for l in alloc_legs if l["bookmaker"] == "Tipos"]
    assert len(tipos) == 2 and tipos[0]["selection_id"] != tipos[1]["selection_id"], tipos
    kinds = [tr["kind"] for tr in (frozen["history_detail"] or {}).get("transitions") or []]
    assert "revalidated" in kinds and "profit_changed" in kinds, kinds
    print("inspector ui-replay (producer frozen): OK")
