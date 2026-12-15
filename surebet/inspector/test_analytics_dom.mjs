// DOM test analytiky (Node + mini-DOM): novy tvar s n, excluded, signed delta;
// render kresli cez textContent, prazdne vzorky ako „–".
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import vm from "node:vm";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const HERE = dirname(fileURLToPath(import.meta.url));

class El {
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase(); this.children = []; this.className = ""; this._text = "";
    this.colSpan = 0;
  }
  get textContent() { return this._text || this.children.map((c) => c.textContent).join(""); }
  set textContent(v) { this._text = String(v ?? ""); this.children = []; }
  appendChild(c) { this.children.push(c); return c; }
}

const sandbox = { document: { createElement: (t) => new El(t) }, console };
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(await readFile(join(HERE, "static", "analytics.js"), "utf8"), sandbox);
assert.equal(typeof sandbox.renderAnalytics, "function");

const evil = '<img src=x onerror="alert(1)">';
const data = {
  available: true, episodes_total: 5, by_state: { invalid: 4, active: 1 },
  by_producer: { inspector: 4, scanner: 1 },
  excluded: { shadow_B: 1, live: 2, other_lane: 0 },
  roi: { n: 5, avg_pct: 4.64, avg_first_pct: 4.4, avg_first_n: 5, avg_best_pct: 5, avg_best_n: 5, median_pct: 4.2 },
  pairs: [{ pair: `${evil} × Stake`, episodes: 1, n: 1, avg_roi_pct: 10 }],
  pairs_most: { pair: `${evil} × Stake`, episodes: 1, n: 1, avg_roi_pct: 10 },
  pairs_least: null,
  books: [{ bookmaker: evil, episodes: 1, share_pct: 20, n: 1, avg_roi_pct: 10 }],
  end_kinds: { expired: 1 }, end_causes: { quote_stale: 1 },
  revalidation: { episodes_with_any: 1, latest_status: { confirmed: 1 }, ever: { confirmed: 1 },
    confirmed: { n: 1, avg_pct: 3.9 }, signed_delta: { n: 3, avg_pct: -1.4333 } },
  raw_vs_confirmed: { raw: { n: 5, avg_pct: 4.64 }, confirmed: { n: 1, avg_pct: 3.9 },
    paired: { n: 1, avg_raw_pct: 4.2, avg_confirmed_pct: 3.9, avg_delta_pct: -0.3 } },
  missing: { profit: 0, books: 0, first_profit: 0, best: 0 },
};

const root = new El("div");
sandbox.renderAnalytics(root, data);
const text = root.textContent;
assert.ok(text.includes("Analytika arbitráže"), text);
assert.ok(text.includes("4,64 %"), text);
assert.ok(text.includes("n=5"), text);
assert.ok(text.includes(evil), "nazov ako text");
assert.ok(text.includes("tieň B 1"), text);
assert.ok(text.includes("Signed rozdiel"), text);
assert.ok(text.includes("−1,43 %") || text.includes("-1,43 %"), text);
assert.ok(!text.includes("undefined"), text);

const root2 = new El("div");
sandbox.renderAnalytics(root2, { available: false, episodes_total: 0 });
assert.ok(root2.textContent.includes("nie je k dispozícii"), root2.textContent);
console.log("analytics dom: OK");
