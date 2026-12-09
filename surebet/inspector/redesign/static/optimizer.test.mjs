// node surebet/inspector/redesign/static/optimizer.test.mjs
import assert from "node:assert/strict";
import { suggest, evaluate, tierOf, linkedStakes, toCents } from "./optimizer.js";

const eur = (c) => c / 100;

// 1) zadaný vklad sa ponechá a protinoha je čistá (9,01 → 9)
{
  const r = suggest({ prices: [2.08, 2.08], anchorIndex: 1, anchorEur: 9.01 });
  assert.equal(r.keepAnchor.stakes[1], 901);
  assert.equal(r.keepAnchor.stakes[0], 900, "protinoha 9,01 → 9 €");
  assert.ok(r.keepAnchor.profitable);
  // 17,25 € sa nezobrazí ako „ideál“: zaokrúhlená protinoha je celé euro
  const q = suggest({ prices: [1.9, 2.4], anchorIndex: 1, anchorEur: 17.25 });
  assert.equal(q.keepAnchor.stakes[1], 1725);
  assert.ok(q.keepAnchor.stakes[0] % 100 === 0 || q.keepAnchor.tier === 0);
}

// 2) 20 € pri 2.10 / 2.05: ponuka obsahuje ÷10, ÷5 aj celé eurá a každá kombinácia pokrýva obe nohy
{
  const r = suggest({ prices: [2.1, 2.05], anchorIndex: 0, anchorEur: 20 });
  const tiers = new Set(r.ranked.map((x) => x.tier));
  assert.ok(tiers.has(3) && tiers.has(2) && tiers.has(1), [...tiers].join());
  for (const x of r.ranked) {
    assert.ok(x.covered && x.stakes.every((s) => s > 0));
    // výplata každého výsledku sedí s vkladom × kurzom
    x.stakes.forEach((s, i) => assert.equal(x.payouts[i], Math.round(s * [2.1, 2.05][i])));
    assert.equal(x.profit, Math.min(...x.payouts) - x.total);
  }
  assert.ok(r.ranked.find((x) => x.tier === 3).stakes.every((s) => s % 1000 === 0));
}

// 3) zaokrúhlenie, ktoré zničí zisk, sa nikdy neoznačí ako ziskové
{
  const r = suggest({ prices: [2.02, 2.03], anchorIndex: 0, anchorEur: 10 }); // teor. ROI ≈ 0,25 %
  for (const x of r.ranked) assert.equal(x.profitable, x.profit > 0);
  const clean10 = r.ranked.find((x) => x.tier === 3);
  if (clean10 && clean10.profit <= 0) assert.equal(clean10.profitable, false);
}

// 4) poradie: ziskové pred stratovými, potom ROI (v toleranci) a až potom čistota
{
  const r = suggest({ prices: [2.1, 2.1], anchorIndex: 0, anchorEur: 50, limit: 20 });
  assert.equal(r.ranked[0].profitable, true);
  assert.deepEqual(r.ranked[0].stakes, [5000, 5000]); // symetrické kurzy → presné aj čisté
}

// 5) tri nohy (1X2): všetky tri vklady kladné, výplaty vyvážené v rámci kroku
{
  const r = suggest({ prices: [3.6, 3.7, 2.9], budgetEur: 100 });
  const b = r.ranked[0];
  assert.equal(b.stakes.length, 3);
  assert.ok(b.covered);
  assert.ok(b.total > 9000 && b.total < 11000, String(b.total));
}

// 6) zostatok: kombinácia nad zostatkom sa nikdy nezaradí pred realizovateľnú
{
  const r = suggest({ prices: [2.1, 2.05], anchorIndex: 0, anchorEur: 100, balancesEur: [1000, 40] });
  assert.equal(r.ranked[0].fitsBalance, r.ranked.some((x) => x.fitsBalance));
}

// 7) neplatné vstupy
assert.equal(suggest({ prices: [2.0], anchorIndex: 0, anchorEur: 10 }).error, "invalid_prices");
assert.equal(suggest({ prices: [2.0, 1.0], anchorIndex: 0, anchorEur: 10 }).error, "invalid_prices");
assert.equal(suggest({ prices: [2.0, 2.1], anchorIndex: 0, anchorEur: 0 }).error, "invalid_stake");

// 8) evaluate: zisk = najhoršia výplata − vklad
{
  const e = evaluate([2.0, 2.2], [1100, 1000]);
  assert.equal(e.total, 2100);
  assert.deepEqual(e.payouts, [2200, 2200]);
  assert.equal(e.profit, 100);
  assert.ok(Math.abs(e.roi - 4.7619) < 1e-3);
  assert.equal(tierOf([1000, 2000]), 3);
  assert.equal(tierOf([500, 1500]), 2);
  assert.equal(tierOf([700, 1500]), 1);
  assert.equal(tierOf([701, 1500]), 0);
}

// 9) prepojené pole vracia použiteľný návrh pre pravú aj ľavú stranu
{
  const l = linkedStakes([1.8, 2.4], 0, 17.25);
  assert.equal(l.applied.stakes[0], 1725);
  assert.ok(l.applied.covered);
  const r = linkedStakes([1.8, 2.4], 1, 17.25);
  assert.equal(r.applied.stakes[1], 1725);
}

console.log("optimizer: OK");
