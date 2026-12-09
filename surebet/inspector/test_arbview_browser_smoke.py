"""Izolovaný browser smoke karty Arbitráž (EH-002): 6-bunková matica v jednom rendere.

Spúšťa skutočný Chrome for Testing (managed, headless) proti about:blank — žiadne
GET /api/arb, žiadna bookmaker prevádzka. app.js sa injektuje priamo do stránky,
karty sa renderujú čistou fixtúrou (rovnaká cesta ako EH-002 dôkaz), sieť sa počíta
cez CDP Network domény. Výstup: JSON artefakt + screenshot.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP_JS = HERE / "static" / "app.js"
CSS = HERE / "static" / "app.css"
DEFAULT_CHROME = ("/Users/nkubala/.agent-browser/browsers/chrome-149.0.7827.54/"
                  "Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing")

# Výrazy hodnotené v stránke (app.js musí byť načítaný). Matrix EH:
# confirmed actionable / non-actionable / expired × s/bez deep-linku.
MATRIX_JS = r"""
(() => {
  const results = [];
  const baseLegs = (withDl) => [{
    outcome: "home", bookmaker: "FortunaSK", source: "prematch", fixture: "fx1",
    market_id: "1", selection_id: "s1", price: 2.03, stake: 50, updated: 95, expires: 110,
    market_name: "1X2", selection_name: "home",
    deep_link: withDl ? { betslip_url: "https://example.test/betslip/1", market_url: null, event_url: "https://www.fortuna.sk/event/1", best_navigation_url: null, limitations: [] } : { betslip_url: null, market_url: null, event_url: "https://www.fortuna.sk/event/1", best_navigation_url: null, limitations: ["market_link_unavailable"] },
    link: null,
  }];
  const mkOpp = (key, over) => ({
    key, state: "active", live: false, profit: 4.0, best_profit: 4.0, changes: 0,
    identity_verified: true, identity_valid_until: 110, identity_provisional: false, actionable_until: 10**9,
    actionable: over.actionable, settlement: "verified", settlement_status: "compatible", klass: "confirmed",
    event: { home: "A", away: "B", sport: "soccer", league: "Liga", start: 2000, live: false, score: "" },
    market: "h2h_regtime", label: "Víťaz / 1X2", first_seen: 90,
    legs: baseLegs(over.withDl),
    revalidation: over.revalidation,
    allocation: over.allocation || null,
    match_confidence: { score: 95, pairs: [] }, anomalies: { has_anomaly: false },
    equivalence: { engine_key: "h2h_regtime", period_scope: [], verified: true },
  });
  const allocOk = { valid: true, guarantee_safe: true, preliminary: false, total_stake: 100,
    worst_payout: 101.5, profit_eur: 1.5, profit_pct: 1.5, theoretical_profit_pct: 1.5, delta_pct: 0,
    rounding_note: "cents_recomputed", payout_basis: "market_outcomes", constraints: [], uncertainty: [],
    states: [{ state: "home", payout: 101.5, profit_eur: 1.5, profit_pct: 1.5 }],
    legs: [{ outcome: "home", bookmaker: "FortunaSK", price: 2.03, stake: 50, payout: 101.5, fixture_id: "fx1", fixture: "fx1", market_id: "1", selection_id: "s1" }] };
  const estAlloc = { ...allocOk, guarantee_safe: false, preliminary: true, total_stake: 100,
    worst_payout: 103, profit_eur: 3, profit_pct: 3,
    legs: [{ outcome: "home", bookmaker: "FortunaSK", price: 2.03, stake: 50, payout: 101.5, fixture_id: "fx1", fixture: "fx1", market_id: "1", selection_id: "s1" }] };
  const estOpp = (key, priceOverride) => {
    const o = mkOpp(key, { actionable: false, withDl: true,
      revalidation: { status: "estimated", estimated_profit: 3.0, confirmed_profit: null,
        guarantee_verified: false, completed_at: 99, allocation: estAlloc,
        legs: [{ bookmaker: "FortunaSK", fixture_id: "fx1", market_id: "1", selection_id: "s1", outcome: "home", price: 2.03, confirmed_at: 99 }] } });
    o.allocation = null; o.preliminary_allocation = estAlloc;
    if (priceOverride != null) o.legs = o.legs.map((l) => ({ ...l, price: priceOverride }));
    return o;
  };
  const cases = [
    ["confirmed-actionable+dl", mkOpp("c1", { actionable: true, withDl: true, revalidation: { status: "confirmed", confirmed_profit: 1.5, allocation: allocOk, legs: [{ bookmaker: "FortunaSK", fixture_id: "fx1", market_id: "1", selection_id: "s1", outcome: "home", price: 2.03, confirmed_at: 99 }] }, allocation: allocOk }), 100],
    ["confirmed-actionable-dl", mkOpp("c2", { actionable: true, withDl: false, revalidation: { status: "confirmed", confirmed_profit: 1.5, allocation: allocOk, legs: [{ bookmaker: "FortunaSK", fixture_id: "fx1", market_id: "1", selection_id: "s1", outcome: "home", price: 2.03, confirmed_at: 99 }] }, allocation: allocOk }), 100],
    ["confirmed-nonactionable+dl", mkOpp("c3", { actionable: false, withDl: true, revalidation: { status: "confirmed", confirmed_profit: 1.5, allocation: allocOk, legs: [{ bookmaker: "FortunaSK", fixture_id: "fx1", market_id: "1", selection_id: "s1", outcome: "home", price: 2.03, confirmed_at: 99 }] }, allocation: allocOk }), 100],
    ["confirmed-nonactionable-dl", mkOpp("c4", { actionable: false, withDl: false, revalidation: { status: "confirmed", confirmed_profit: 1.5, allocation: allocOk, legs: [{ bookmaker: "FortunaSK", fixture_id: "fx1", market_id: "1", selection_id: "s1", outcome: "home", price: 2.03, confirmed_at: 99 }] }, allocation: allocOk }), 100],
    ["expired+dl", mkOpp("c5", { actionable: true, withDl: true, revalidation: { status: "detected" } }), 111],
    ["expired-dl", mkOpp("c6", { actionable: true, withDl: false, revalidation: { status: "detected" } }), 111],
    ["estimated-exact", estOpp("e1"), 100],
    ["estimated-priceflip", estOpp("e2", 2.60), 100],
  ];
  const a = { running: true };
  for (const [kind, o, n] of cases) {
    try {
      const html = oppCard(o, a, n, new Set());
      const tmp = document.createElement("div");
      tmp.innerHTML = html;
      const text = tmp.textContent.replace(/\s+/g, " ").trim();
      const links = [...tmp.querySelectorAll("a")].map((x) => x.getAttribute("href"));
      results.push({ kind, ok: true, text: text.slice(0, 220), links, hasBetslip: links.some((h) => h && h.includes("betslip")), hasStake: text.includes("50.00 €"), hasEstimated: text.includes("odhad"), hasConfirmedWord: /(^| )potvrdená( |$)/.test(text), hasDetectedWord: text.includes("detekovaná") });
    } catch (e) {
      results.push({ kind, ok: false, error: String(e), stack: String(e.stack).split("\n").slice(0, 4) });
    }
  }
  try {
    const histGroup = { group_key: "g-smoke", state: "invalid", active: false, sport: "soccer", live: false, end_kind: "expired",
      event: { home: "Domáci <b>X</b>", away: "Hostia", sport: "soccer", league: "Liga" }, label: "Víťaz", profit: 4,
      last_seen: 100, identity_verified: true, publication_verified: true, economics: {basis:"allocation",total_stake:100,expected_profit_eur:4,worst_payout:104,profit_pct:4,preliminary:false,guarantee_safe:true,payout_basis:"market_outcomes",legs:[{outcome:"home",bookmaker:"FortunaSK",price:2.1,stake:50},{outcome:"away",bookmaker:"NikeSK",price:2.2,stake:50}]}, episodes: [{ id: 7, state: "invalid", last_seen: 100, end_kind: "expired", profit: 4, identity_verified: true, publication_verified: true, economics: {basis:"allocation",total_stake:100,expected_profit_eur:4,worst_payout:104,profit_pct:4,preliminary:false,guarantee_safe:true,payout_basis:"market_outcomes",legs:[{outcome:"home",bookmaker:"FortunaSK",price:2.1,stake:50},{outcome:"away",bookmaker:"NikeSK",price:2.2,stake:50}]},
        latest: { event: { home: "Domáci <b>X</b>", away: "Hostia", sport: "soccer", league: "Liga" }, label: "Víťaz",
          legs: [{ outcome: "home", bookmaker: "FortunaSK", price: 2.1, stake: 50 }, { outcome: "away", bookmaker: "NikeSK", price: 2.2, stake: 50 }] },
        transitions: [] }] };
    const histHtml = histCardHtml(histGroup);
    const htmp = document.createElement("div"); htmp.innerHTML = histHtml;
    const htext = htmp.textContent.replace(/\s+/g, " ").trim();
    results.push({ kind: "history-card", ok: true, text: htext.slice(0, 400),
      hasCard: histHtml.includes("histgroup") && histHtml.includes("data-group-key=\"g-smoke\""),
      hasMoney: htext.includes("4.00 %") && htext.includes("100.00 €") && htext.includes("Expirované") && htext.includes("očakávaný zisk") && htext.includes("4.00 €") && htext.includes("kryté"),
      hasNoTimeline: !histHtml.includes("data-histtrans") && htmp.querySelectorAll("a,button").length === 0 && !histHtml.includes("<b>X</b>") && !histHtml.includes("expired"),
      leaksConfirmed: histHtml.includes("data-histepisodes") || histHtml.includes("confirmed_profit") });
  } catch (e) {
    results.push({ kind: "history-card", ok: false, error: String(e), stack: String(e.stack).split("\n").slice(0, 4) });
  }
  // Všetkých 8 kariet naraz (jeden render) — zachytí prípadný pád na prvej akčnej karte.
  try {
    document.querySelector("#app").innerHTML = cases.map(([, o, n]) => oppCard(o, a, n, new Set())).join("");
    results.push({ kind: "render-all-6", ok: true, cards: document.querySelectorAll(".opp").length,
      visible: document.querySelector("#app").innerText.replace(/\s+/g, " ").trim().slice(0, 600) });
  } catch (e) {
    results.push({ kind: "render-all-6", ok: false, error: String(e), stack: String(e.stack).split("\n").slice(0, 4) });
  }
  return results;
})()
"""


SHELL = """<!doctype html><html lang="sk"><head><meta charset="utf-8"><title>smoke</title></head><body>
<header class="top"><nav id="tabs" class="tabs"></nav>
<div class="top-right"><span id="conn" class="conn"><i></i><span>pripája sa…</span></span><span id="clock" class="mono"></span></div></header>
<div id="outage-bar"></div><main id="app"></main></body></html>"""


def run(chrome: str, out_json: Path, out_png: Path) -> int:
    from playwright.sync_api import sync_playwright

    app_js = APP_JS.read_text(encoding="utf-8")
    css = CSS.read_text(encoding="utf-8")
    requests: list[str] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chrome, headless=True,
                                     args=["--disable-dev-shm-usage", "--no-sandbox"])
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.on("request", lambda r: requests.append(r.url))
        page.route("**/*", lambda route: route.abort())
        page.set_content(SHELL)
        page.add_style_tag(content=css)
        page.add_script_tag(content=app_js)
        page.wait_for_timeout(400)
        results = page.evaluate(MATRIX_JS)
        page.wait_for_timeout(300)
        browser.close()

    rendered_all = next((r for r in results if r.get("kind") == "render-all-6"), {})
    fails = [r for r in results if not r.get("ok")]
    by_kind = {r.get("kind"): r for r in results}
    est_exact = by_kind.get("estimated-exact") or {}
    est_flip = by_kind.get("estimated-priceflip") or {}
    hist_est = by_kind.get("history-card") or {}
    est_ok = (
        est_exact.get("hasEstimated") is True and est_exact.get("hasStake") is True
        and est_exact.get("hasBetslip") is False and est_exact.get("hasConfirmedWord") is False
        and est_exact.get("hasDetectedWord") is False
        and est_flip.get("hasEstimated") is True and est_flip.get("hasStake") is False
        and est_flip.get("hasBetslip") is False and est_flip.get("hasConfirmedWord") is False
        and est_flip.get("hasDetectedWord") is False
        and hist_est.get("hasCard") is True and hist_est.get("hasMoney") is True
        and hist_est.get("hasNoTimeline") is True and hist_est.get("leaksConfirmed") is False
    )
    report = {
        "matrix": results,
        "network_requests": requests,
        "network_count": len(requests),
        "render_all_6": rendered_all,
        "estimated_ok": est_ok,
        "passed": not fails and rendered_all.get("cards") == 8 and len(requests) == 0 and est_ok and all((r.get("hasBetslip") is True) == (r.get("kind") == "confirmed-actionable+dl") for r in results if r.get("kind") not in ("render-all-6", "history-card")),
    }
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report["passed"] else 1



def screenshot_only(chrome: str, report: dict, out_png: Path) -> None:
    from playwright.sync_api import sync_playwright

    app_js = APP_JS.read_text(encoding="utf-8")
    css = CSS.read_text(encoding="utf-8")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chrome, headless=True,
                                     args=["--disable-dev-shm-usage", "--no-sandbox"])
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.route("**/*", lambda route: route.abort())
        page.set_content(SHELL)
        page.add_style_tag(content=css)
        page.add_script_tag(content=app_js)
        page.evaluate(MATRIX_JS)
        page.wait_for_timeout(300)
        page.screenshot(path=str(out_png), full_page=True)
        browser.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--chrome", default=DEFAULT_CHROME)
    ap.add_argument("--out-dir", required=True, help="externý adresár mimo balíka (napr. ~/Projekty/surebet-scanner-evidence/arb-integration-20261208)")
    args = ap.parse_args()
    if not Path(args.chrome).exists():
        print(f"Chrome for Testing sa nenašiel: {args.chrome}", file=sys.stderr)
        return 2
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_json = out_dir / "EH-002-matrix.json"
    out_png = out_dir / "EH-002-matrix.png"
    t0 = time.time()
    rc = run(args.chrome, out_json, out_png)
    report = json.loads(out_json.read_text(encoding="utf-8"))
    screenshot_only(args.chrome, report, out_png)
    for r in report["matrix"]:
        if r.get("ok"):
            extra = f" links={r.get('links')}" if "links" in r else f" cards={r.get('cards')}"
            print(f"OK  {r['kind']}{extra}")
            if r.get("visible"):
                print(f"    visible: {r['visible'][:300]}")
        else:
            print(f"FAIL {r['kind']}: {r.get('error')} :: {r.get('stack')}")
    print(f"network_requests={report['network_count']} {report['network_requests']}")
    print(f"artifact: {out_json}  screenshot: {out_png}  ({time.time() - t0:.1f}s)")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
