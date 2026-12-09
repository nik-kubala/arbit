"""Izolovaný browser operátor scenár Incorrect-match tokenov (EH-OP).

Spúšťa skutočný Chromium (Playwright default, headless; voliteľne
`--chrome <binárka>` pre lokálne nainštalovaný browser) proti shellu
servírovanému z loopback HTTP — about:blank nemá localStorage kvôli opaque
origin, preto reálny origin. Žiadne produkčné volania, žiadne bookmaker
požiadavky. app.js sa injektuje priamo do stránky; `window.fetch` sa v stránke
nahrádza atrapou, ktorá vracia fixtúry (400 episode_mismatch / 200 complete /
sietová strata) — Playwright route sa nepoužíva. Scenáre sú operátor-vedené:

1. Klik Incorrect match → prompt dôvodu → 400 episode_mismatch:
   token sa z lokálneho úložiska odstráni, baner pomenúva 400 + nástupcu.
2. Klik Incorrect match → prompt dôvodu → fetch hodí (stratená odpoveď pred
   journalom): token s dôvodom/attempt/epizódou prežije, baner hovorí poctivo.
3. "Skúsiť znova" re-pošle zachovaný dôvod a rovnaký attempt_id; 200 complete
   token odstráni.
4. Duplicate report_id cez rôzne attempt_id = jeden token (dedupe pri načítaní);
   úspech odstráni všetky kópie toho reportu.
5. Blokované localStorage (setItem hodí): token žije len v pamäti stránky,
   baner hovorí "len v pamäti stránky", nikdy netvrdí trvalé uloženie; reload
   ho stratí (volatile), zatiaľ čo durable token reload prežije.

Výstup: JSON artefakt + screenshot v externom adresári mimo balíka.
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP_JS = HERE / "static" / "app.js"
CSS = HERE / "static" / "app.css"
DEFAULT_CHROME = None  # None = Playwright bundled Chromium; --chrome overrides

SHELL = """<!doctype html><html lang="sk"><head><meta charset="utf-8"><title>op</title></head><body>
<header class="top"><nav id="tabs" class="tabs"></nav>
<div class="top-right"><span id="conn" class="conn"><i></i><span>pripája sa…</span></span><span id="clock" class="mono"></span></div></header>
<div id="outage-bar"></div><main id="app"></main></body></html>"""

NOW0 = 1_800_000_100

SETUP_JS = r"""
window.__posts = [];
window.__responder = { mode: "mismatch400" };
window.fetch = async (url, opts) => {
  const u = String(url);
  if (u.includes("/api/arb/incorrect-match")) {
    let body = {};
    try { body = JSON.parse(opts.body || "{}"); } catch (e) {}
    window.__posts.push({ url: u, body });
    if (window.__responder.mode === "drop") throw new TypeError("Failed to fetch");
    if (window.__responder.mode === "ok200") {
      return { ok: true, status: 200, json: async () => ({ ok: true, status: "complete",
        report_id: window.__responder.report_id || "rep-chrome-1", review_id: "rev-1",
        episode_since: body.episode_since }) };
    }
    return { ok: false, status: 400, json: async () => ({ error: "episode_mismatch" }) };
  }
  if (u.includes("/api/arb/history")) return { ok: true, status: 200, json: async () => ({ enabled: true, rows: [], total: 0, next_cursor: null, next_before: null }) };
  if (u.includes("/api/books")) return { ok: true, status: 200, json: async () => ({ now: NOW0 + 100, books: [], ingest: false }) };
  if (u.includes("/api/arb")) return { ok: true, status: 200, json: async () => window.__arbState };
  return { ok: true, status: 200, json: async () => ({}) };
};
window.__arbState = { now: NOW0 + 100, running: true, runs: 1, started_at: NOW0 - 60, last_run: NOW0 - 5, stopped_at: null,
  error: null, params: { min_profit: 1, stake: 100 },
  config: { min_profit: 1, live_min_profit: 2, stake: 100, round_to: 1, max_age_prematch_sec: 120, max_age_live_sec: 30, live_sports: [] },
  eligibility: { ok: true, families: { FortunaSK: ["FortunaSK"] }, excluded: [], reason: "" },
  counts: { prematch: 1, live: 0, events: {} },
  opportunities: [{ key: "kchrome1", sig: "kchrome1", state: "active", live: false, profit: 5, best_profit: 6,
    event: { home: "Domáci", away: "Hostia", sport: "soccer", league: "Liga", start: NOW0 + 3600, live: false, score: "" },
    market: "h2h_regtime", label: "Víťaz / 1X2", identity_verified: true, identity_valid_until: NOW0 + 600,
    settlement: "verified", settlement_status: "compatible", klass: "detected", changes: 1,
    first_seen: NOW0 - 120, active_since: NOW0 - 120, actionable_until: NOW0 + 3600,
    legs: [{ bookmaker: "FortunaSK", outcome: "home", price: 2.08, stake: null, updated: NOW0 - 30, fixture: "fx-FortunaSK", source: "prematch", market_id: "m1", selection_id: "s-home", market_name: "1X2", selection_name: "home", deep_link: { betslip_url: null, market_url: null }, link: null },
           { bookmaker: "NikeSK", outcome: "away", price: 2.2, stake: null, updated: NOW0 - 45, fixture: "fx-NikeSK", source: "prematch", market_id: "m1", selection_id: "s-away", market_name: "1X2", selection_name: "away", deep_link: { betslip_url: null, market_url: null }, link: null }],
    match_confidence: { score: 95, pairs: [] }, anomalies: { has_anomaly: false }, revalidation: { status: "detected" } }] };
"""


def stored_tokens(page):
    return page.evaluate(
        "() => JSON.parse(localStorage.getItem('surebet.inspector.arb.incorrect-match-pending') || '[]')")


def boot(page, app_js, css, base_url):
    # Real loopback origin: about:blank has no localStorage (opaque origin),
    # so the shell is served over HTTP. app.js is injected as a script tag so
    # dialog/fetch stubs installed by SETUP_JS stay authoritative.
    page.route("**/api/**", lambda route: route.abort())
    page.goto(base_url + "/?boot=" + str(int(time.time() * 1000)) + "#/arb")
    page.add_style_tag(content=css)
    page.evaluate(SETUP_JS.replace("NOW0", str(NOW0)))
    page.add_script_tag(content=app_js)
    page.wait_for_timeout(400)
    page.evaluate("() => { location.hash = '#/arb'; onRoute(); }")
    page.wait_for_timeout(300)


def run(chrome: str | None, out_json: Path, out_png: Path) -> int:
    from playwright.sync_api import sync_playwright

    app_js = APP_JS.read_text(encoding="utf-8")
    css = CSS.read_text(encoding="utf-8")
    results: list[dict] = []

    def check(name, cond, detail=""):
        results.append({"name": name, "ok": bool(cond), "detail": str(detail)[:500]})

    class _Shell(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = SHELL.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):  # noqa: D102
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Shell)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{srv.server_port}"
    with sync_playwright() as pw:
        launch_kw = {"headless": True, "args": ["--disable-dev-shm-usage", "--no-sandbox"]}
        if chrome:
            launch_kw["executable_path"] = chrome
        browser = pw.chromium.launch(**launch_kw)
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.on("dialog", lambda d: d.accept("Operátor: nesprávny pár v Chrome"))

        # --- Scenár 1: first-send → 400 episode_mismatch (terminal) ---
        boot(page, app_js, css, base_url)
        page.click('[data-incorrect-match="kchrome1"]')
        page.wait_for_timeout(700)
        toks = stored_tokens(page)
        msg = page.text_content("#arbctl") or ""
        check("S1 400 removes token", toks == [], toks)
        check("S1 banner names 400 episode_mismatch + untouched successor",
              "400" in msg and "episode_mismatch" in msg and "Nástupca nebol dotknutý" in msg, msg[:300])
        check("S1 no pending banner", page.query_selector("[data-im-pending]") is None)
        posts = page.evaluate("() => window.__posts")
        check("S1 request carried reason",
              posts and posts[-1]["body"].get("reason") == "Operátor: nesprávny pár v Chrome", posts)
        page.screenshot(path=str(out_png.with_name("operator-S1-400.png")), full_page=True)

        # --- Scenár 2: first-send lost → token+reason prežijú, retry s dôvodom ---
        boot(page, app_js, css, base_url)
        page.evaluate("() => { window.__responder.mode = 'drop'; }")
        page.click('[data-incorrect-match="kchrome1"]')
        page.wait_for_timeout(700)
        toks = stored_tokens(page)
        banner = page.text_content("[data-im-pending]") or ""
        check("S2 lost first send keeps token with reason",
              len(toks) == 1 and toks[0].get("reason") == "Operátor: nesprávny pár v Chrome"
              and toks[0].get("attempt_id") and toks[0].get("episode_since") == NOW0 - 120, toks)
        check("S2 banner durable wording", "token zostáva uložený" in banner
              and "len v pamäti stránky" not in banner, banner[:300])
        page.evaluate("() => { window.__responder.mode = 'ok200'; window.__responder.report_id = 'rep-chrome-1'; }")
        page.click("[data-im-retry]")
        page.wait_for_timeout(700)
        toks = stored_tokens(page)
        posts = page.evaluate("() => window.__posts")
        check("S2 retry success removes token", toks == [], toks)
        check("S2 retry resent same reason+attempt",
              posts and posts[-1]["body"].get("reason") == "Operátor: nesprávny pár v Chrome"
              and posts[-1]["body"].get("attempt_id") == page.evaluate("() => window.__posts[0].body.attempt_id")
              if posts else False, posts)
        page.screenshot(path=str(out_png.with_name("operator-S2-retry.png")), full_page=True)

        # --- Scenár 3: duplicate report_id cez rôzne attempty = jeden token ---
        boot(page, app_js, css, base_url)
        page.evaluate("""() => {
          imPendingSave([
            {key:"kchrome1", report_id:"rep-dup", episode_since:%d, attempt_id:"att-a", reason:"prvý", label:"A vs B", since:1},
            {key:"kchrome1", report_id:"rep-dup", episode_since:%d, attempt_id:"att-b", reason:"druhý", label:"A vs B", since:2},
            {key:"kchrome1", report_id:null, episode_since:%d, attempt_id:"att-succ", reason:"nástupca", label:"A vs B", since:3}]);
          renderArbBody();
        }""" % (NOW0 - 120, NOW0 - 120, NOW0 - 60))
        page.wait_for_timeout(300)
        loaded = page.evaluate("() => imPendingLoad()")
        check("S3 load dedupes one report_id across attempts",
              sum(1 for t in loaded if t.get("report_id") == "rep-dup") == 1, loaded)
        page.evaluate("() => { window.__responder.mode = 'ok200'; window.__responder.report_id = 'rep-dup'; }")
        page.click('[data-im-retry="rep-dup"]')
        page.wait_for_timeout(700)
        toks = stored_tokens(page)
        check("S3 success removes all copies of report, successor token stays",
              toks and all(t.get("report_id") != "rep-dup" for t in toks)
              and any(t.get("attempt_id") == "att-succ" for t in toks), toks)
        page.screenshot(path=str(out_png.with_name("operator-S3-dup.png")), full_page=True)

        # --- Scenár 4: localStorage nedostupné → volatile, poctivý baner ---
        boot(page, app_js, css, base_url)
        page.evaluate("() => { localStorage.clear(); imPendingSave([]); }")
        page.evaluate("""() => {
          const orig = Storage.prototype.setItem;
          window.__origSet = orig;
          Storage.prototype.setItem = () => { throw new DOMException("QuotaExceededError"); };
        }""")
        page.evaluate("() => { window.__responder.mode = 'drop'; }")
        page.click('[data-incorrect-match="kchrome1"]')
        page.wait_for_timeout(700)
        banner = page.text_content("[data-im-pending]") or ""
        vol = page.evaluate("() => imPendingLoad()")
        check("S4 volatile token kept in memory", len(vol) == 1 and bool(vol[0].get("attempt_id")), vol)
        check("S4 banner says memory-only, never durable",
              "len v pamäti stránky" in banner and "token zostáva uložený" not in banner.replace("len v pamäti stránky (po obnovení stránky sa stratí)", ""), banner[:400])
        raw = page.evaluate("() => localStorage.getItem('surebet.inspector.arb.incorrect-match-pending')")
        check("S4 nothing written to localStorage", raw in (None, "[]"), raw)
        page.screenshot(path=str(out_png.with_name("operator-S4-volatile.png")), full_page=True)
        # Reboot (same origin, fresh JS context, app.js reinjected): the
        # in-memory token is gone — a durable claim would have lied. Restore
        # setItem first so the new context can actually persist again.
        page.evaluate("() => { Storage.prototype.setItem = window.__origSet; }")
        boot(page, app_js, css, base_url)
        check("S4 volatile token gone after reload",
              page.evaluate("() => imPendingLoad().length") == 0)

        # --- Scenár 5: durable token reload prežije ---
        page.evaluate("() => { localStorage.clear(); imPendingSave([]); }")
        boot(page, app_js, css, base_url)
        page.evaluate("""() => {
          imPendingUpsert({key:"kchrome1", report_id:null, episode_since:%d, attempt_id:"att-durable",
                           reason:"trvalý dôvod", label:"A vs B", since:1});
        }""" % (NOW0 - 120))
        page.wait_for_timeout(200)
        # Reboot, not page.reload(): the shell does not bundle app.js, so a
        # raw reload would drop the injected script (fresh context re-runs
        # boot's injection; localStorage on this origin survives).
        boot(page, app_js, css, base_url)
        durable = page.evaluate("() => imPendingLoad()")
        check("S5 durable token survives reload",
              len(durable) == 1 and durable[0].get("attempt_id") == "att-durable"
              and durable[0].get("reason") == "trvalý dôvod", durable)
        banner = page.evaluate("() => imPendingBanner()")
        check("S5 banner durable wording", "token zostáva uložený" in banner
              and "len v pamäti stránky" not in banner, banner[:300])

        browser.close()
    srv.shutdown()

    passed = all(r["ok"] for r in results)
    report = {"scenarios": results, "passed": passed}
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    for r in results:
        print(f"{'OK ' if r['ok'] else 'FAIL'} {r['name']}" + ("" if r["ok"] else f" :: {r['detail']}"))
    print(f"artifact: {out_json} ({time.time():.0f})")
    return 0 if passed else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--chrome", default=DEFAULT_CHROME)
    ap.add_argument("--out-dir", required=True, help="externý adresár mimo balíka")
    args = ap.parse_args()
    if args.chrome and not Path(args.chrome).exists():
        print(f"Chrome sa nenašiel: {args.chrome}", file=sys.stderr)
        return 2
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    return run(args.chrome, out_dir / "operator-incorrect-match.json",
               out_dir / "operator-incorrect-match.png")


if __name__ == "__main__":
    raise SystemExit(main())
