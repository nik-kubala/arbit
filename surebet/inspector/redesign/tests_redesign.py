"""Testy redesignu: optimalizátor vkladov (JS) proti enginu `allocation_presentation` + JS testy modelov.

python -m surebet.inspector.redesign.tests_redesign   (JS časť vyžaduje `node`; bez neho sa preskočí a vypíše)
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from ...arbitrage import allocation_presentation
from ...models import CONFIRMED

STATIC = Path(__file__).parent / "static"
# (kurzy, index zadanej nohy, zadaný vklad v €)
CASES = [([2.1, 2.05], 0, 20.0), ([1.9, 2.4], 1, 17.25), ([2.08, 2.08], 1, 9.01),
         ([2.85, 2.94, 3.57], 0, 36.0), ([2.02, 2.03], 0, 10.0), ([1.95, 2.0, 7.5], 2, 15.0)]

_DUMP = """
import { suggest } from "%s/optimizer.js";
const out = [];
for (const [prices, i, eur] of %s) {
  const r = suggest({ prices, anchorIndex: i, anchorEur: eur });
  out.push({ prices, ranked: r.ranked.map((x) => ({ stakes: x.stakes, roi: x.roi, profit: x.profit, profitable: x.profitable })) });
}
console.log(JSON.stringify(out));
"""


def _node() -> str | None:
    return shutil.which("node")


def _engine(prices, stakes_c):
    market, names = ("totals_2.5", ("over", "under")) if len(prices) == 2 else ("h2h", ("home", "draw", "away"))
    legs = [{"outcome": names[n], "bookmaker": f"B{n}", "price": p, "stake": s / 100, "market": market}
            for n, (p, s) in enumerate(zip(prices, stakes_c))]
    return allocation_presentation(legs, None, sport="football", settlement="verified", klass=CONFIRMED, market=market)


def run() -> None:
    node = _node()
    if not node:
        print("redesign: node nenájdený – JS testy a krížová kontrola optimalizátora preskočené")
        return
    dump = subprocess.run([node, "--input-type=module", "-e", _DUMP % (STATIC.as_posix(), json.dumps(CASES))],
                          capture_output=True, text=True, check=True).stdout
    checked = 0
    for case in json.loads(dump):
        assert case["ranked"], case["prices"]
        for cand in case["ranked"]:
            pres = _engine(case["prices"], cand["stakes"])
            assert pres["payout_basis"] == "market_outcomes", pres.get("payout_basis")
            # Zisk a ROI po zaokrúhlení musia sedieť s enginom (engine zaokrúhľuje na 0,01 p. b.)
            assert abs(pres["profit_pct"] - cand["roi"]) < 0.011, (case["prices"], cand, pres["profit_pct"])
            # Návrh označený ako ziskový nesmie byť u enginu stratový
            assert cand["profitable"] == (pres["profit_pct"] > 0 and cand["profit"] > 0), (cand, pres["profit_pct"])
            checked += 1
    for name in ("optimizer.test.mjs", "arbitrage_model.test.mjs", "current_model.test.mjs",
                 "archive_model.test.mjs", "admin_model.test.mjs", "bettracker.test.mjs"):
        r = subprocess.run([node, str(STATIC / name)], capture_output=True, text=True)
        assert r.returncode == 0, f"{name}: {r.stdout}{r.stderr}"
    print(f"redesign testy prešli ✅ ({checked} kombinácií skontrolovaných proti allocation_presentation)")


if __name__ == "__main__":
    run()
