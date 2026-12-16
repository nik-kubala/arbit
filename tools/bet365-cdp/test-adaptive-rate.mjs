import assert from 'node:assert/strict';
import {AdaptiveRate, retryAfter, rateDisabled} from './adaptive-rate.mjs';

let t = 1000;
const world = (site, config = {}, saved = {}) => {
  let state = saved;
  const d = {now: () => t, sleep: async ms => { t += ms / 1000; }, load: () => state,
    save: patch => { state = {...state, ...patch}; }, cfg: {[`${site}_initial_rps`]: 1,
      [`${site}_adaptive_ceiling_rps`]: 1.1, [`${site}_hard_max_rps`]: 2, [`${site}_rate_window_sec`]: 60, ...config}};
  return {d, make: () => new AdaptiveRate(d, site, 1, 1, 3)};
};
async function window(r, seconds, demand, latency = 0.02, outcome = 'ok') {
  const end = t + seconds;
  while (t < end) {
    if (!await r.pace(() => false)) { t = Math.min(end, r.snapshot().backoff_until); continue; }
    const at = t;
    t += latency;
    r.observe(at, outcome, 'refresh', demand);
  }
}

const a = world('nike'), r = a.make();
await window(r, 140, false);
assert.equal(r.current, 1, 'nepridávať prevádzku ani pri plnom využití bez potreby');
await window(r, 150, true);
assert.ok(r.current > 1 && r.snapshot().adaptive_ceiling_rps > 1.1);
await window(r, 900, true);
assert.equal(r.current, 2);
assert.equal(a.make().current, 2, 'naučené tempo prežije reštart');
assert.equal(new AdaptiveRate({...a.d, cfg: {...a.d.cfg, nike_hard_max_rps: 1.25}}, 'nike', 1, 1, 3).current, 1.25,
  'nové nižšie oprávnenie oreže aj naučené tempo');
const b = world('stake'), q = b.make();
assert.equal(q.current, 1, 'nezávislý rozpočet');
for (let i = 0; i < 3; i++) {
  assert.ok(await r.pace(() => false));
  r.observe(t, 'transient', 'refresh', true);
}
assert.ok(r.current < 2 && r.paused());
assert.ok(a.make().paused());
assert.equal(await r.pace(() => false), false);
assert.equal(q.current, 1);
assert.ok(await q.pace(() => false));
t = r.snapshot().backoff_until + 1;
const slowed = r.current;
await window(r, 200, true);
assert.ok(r.current > slowed && r.current <= 2, 'po stabilizácii sa vracia iba postupne');

const slow = world('nike', {nike_initial_rps: 2}).make();
await window(slow, 130, false, 0.02);
await window(slow, 130, true, 0.35);
assert.ok(slow.current < 2, 'rast latencie aj bez HTTP chyby');

const denied = world('tipsport', {tipsport_hard_max_rps: 10}).make();
assert.equal(denied.snapshot().hard_max_rps, 3, 'fyzický limit volajúceho ostáva');
let allow = true;
assert.ok(await denied.pace(() => !allow));
allow = false;
denied.observe(t, 'restricted', 'refresh', true);
assert.equal(await denied.pace(() => !allow), false, 'adaptácia nenahrádza externý zákaz');
assert.equal(denied.current, 1);

const migrated = world('stake', {}, {cap: 0.4, blockedUntil: t + 10, denied: 3});
const old = migrated.make();
assert.equal(old.current, 0.4);
assert.equal(migrated.d.load().denied, 3);
const limited = world('stake', {stake_hard_max_rps: 0.3}).make();
assert.equal(limited.current, 0.3);
const belowFloor = world('stake', {stake_hard_max_rps: 0.02}).make();
assert.ok(await belowFloor.pace(() => false));
const firstSlowStart = t;
assert.ok(await belowFloor.pace(() => false));
assert.ok(t - firstSlowStart >= 50, 'ani nízky explicitný strop sa nesmie zaokrúhliť nahor');
const disabled = world('stake', {stake_hard_max_rps: 0}).make();
assert.equal(await disabled.pace(() => false), false, 'nulový strop nepovoľuje požiadavky');
assert.equal(retryAfter('25', t), 25);
assert.equal(retryAfter(new Date((t + 60) * 1000).toUTCString(), t) >= 59, true);
assert.equal(retryAfter('garbage', t), 0);
const retrying = world('doxx'), limitedByServer = retrying.make();
assert.ok(await limitedByServer.pace(() => false));
limitedByServer.observe(t, 'transient', 'refresh', false, 30);
const reduced = limitedByServer.current;
t += 1;
limitedByServer.observe(t - 1, 'transient', 'discovery', false, 120);
assert.equal(retrying.make().snapshot().backoff_until, t + 120);
assert.equal(limitedByServer.current, reduced, 'súbežná odpoveď predĺži pauzu bez druhého zníženia');
const waiting = world('nike');
waiting.d.sleep = async ms => { t += ms / 1000; allow = false; };
const guard = waiting.make();
allow = true;
assert.ok(await guard.pace(() => !allow));
assert.equal(await guard.pace(() => !allow), false, 'zákaz prijatý počas čakania');
allow = true;
const starts = [];
waiting.d.sleep = async ms => { await new Promise(resolve => setImmediate(resolve)); t += ms / 1000; };
await Promise.all(Array.from({length: 6}, async () => {
  if (await guard.pace(() => !allow)) starts.push(t);
}));
assert.equal(starts.length, 6);
assert.ok(starts.slice(1).every((at, i) => at - starts[i] >= 1), 'súbežná fronta nezmenší odstup štartov');
// Wave 1: rast až k tvrdému stropu 20/s pri trvalom dopyte, nikdy nad neho; margin 1.0 = pravdivé tempo.
{
  const fast = world('nike', {nike_initial_rps: 1, nike_adaptive_ceiling_rps: 1, nike_hard_max_rps: 20, nike_rate_window_sec: 60});
  const fr = new AdaptiveRate(fast.d, 'nike', 1, 1, 25);
  fr.margin = 1.0;
  // simulovaná práca pri plnej kapacite (využitie ≈ 0,9) so stálym dopytom v zdravých oknách
  for (let iter = 0; iter < 500 && fr.current < 20; iter++) {
    const step = 1 / fr.current;          // reálne tempo: regulátor vypúšťa požiadavky na plnú kapacitu
    const count = Math.floor(60 / step);
    for (let i = 0; i < count; i++) {
      t += step;
      fr.observe(t - 0.02, 'ok', 'refresh', true);
    }
    t += 0.5;                             // doplnenie okna na 60 s
  }
  assert.equal(fr.current, 20, 'zdravý regulátor s dopytom dorastie až na tvrdý strop 20/s: ' + fr.current);
  assert.equal(fr.ceiling <= 20, true, 'strop nikdy nepustí tempo nad hard 20/s');
  assert.equal(fr.snapshot().hard_max_rps, 20);
  // margin 1.0: časovač pri 20/s čaká 0,05 s; 1,1× rezerva by brala len 18,2/s
  t += 1;
  const before = t;
  assert.ok(await fr.pace(() => false));
  assert.ok(await fr.pace(() => false));
  assert.ok(t - before >= 0.0499 && t - before < 0.054, 'margin 1.0 pri 20/s: skutočných 20 požiadaviek/s (' + (t - before).toFixed(4) + ' s)');
  // margin 1.1 (legacy): rovnaké tempo strávi 10 % rezervou – dokumentovaný rozdiel, nie tichá zmena
  const leg = world('nike', {nike_initial_rps: 20, nike_adaptive_ceiling_rps: 20, nike_hard_max_rps: 20});
  const lr = leg.make();
  lr.margin = 1.1;
  const lb = t;
  assert.ok(await lr.pace(() => false));
  assert.ok(await lr.pace(() => false));
  assert.ok(t - lb >= 0.0549, 'margin 1.1 pri 20/s: 18,2 požiadaviek/s (rezerva)');
}
// Pozadie stránky zíva rozpočet: efektívne tempo = current − background; pôvodné tempo sa neprepisuje.
{
  const w2 = world('stake'), r2 = w2.make();
  r2.setBackground(0.6);
  assert.ok(await r2.pace(() => false), 'prvá požiadavka ide hneď (rozohriatie)');
  const t0 = t;
  assert.ok(await r2.pace(() => false), 'druhá požiadavka prejde');
  assert.ok(t - t0 >= 1 / (1 - 0.6) - 1e-9, 'tempo znížené o pozadie 0.6/s: ' + (t - t0));
  assert.equal(r2.current, 1, 'naučené tempo sa nemení – mení sa len efektívne');
  assert.equal(r2.snapshot().background_rps, 0.6);
  assert.equal(r2.snapshot().effective_rps, 0.4);
}
// Pozadie vyčerpá celý rozpočet: žiadna požiadavka (čaká sa a zakaždým sa preverí zákaz), stav je viditeľný.
{
  const w3 = world('stake'), r3 = w3.make();
  w3.d.sleep = async ms => { t += ms / 1000; await new Promise(r => setTimeout(r, 0)); };   // reálny yield: microtask slučka by inak zahltila setImmediate
  r3.setBackground(1.0);
  assert.equal(r3.snapshot().effective_rps, 0);
  const t1 = t;
  let off = false;
  const p = r3.pace(() => off);
  await new Promise(r => setImmediate(r));
  off = true;                                        // zákaz sa preverí aj pri vyčerpanom rozpočte
  assert.equal(await p, false, 'vyčerpaný rozpočet = žiadne vlastné požiadavky');
  assert.ok(t - t1 < 61, 'čakanie je premostené, nie nekonečné');
  r3.setBackground(0);
  assert.equal(r3.snapshot().effective_rps, r3.current, 'bez pozadia pôvodné tempo');
}
// Explicitný aplikačný limit zdroja (Tipsport 429 API_RATE_LIMIT_REACHED): pauza podľa Retry-After,
// naučený strop 80 % tempa pri limite, rast ho neprekročí, prežije reštart a po 2 h bez limitu sa uvoľní.
{
  const w = world('tipsport', {tipsport_initial_rps: 1, tipsport_adaptive_ceiling_rps: 1, tipsport_hard_max_rps: 3});
  const lim = w.make();
  assert.equal(lim.snapshot().learned_limit_rps, undefined, 'bez limitu žiadny naučený strop (ani kľúč)');
  await window(lim, 300, true);
  const before = lim.current;
  assert.ok(before > 1, 'tlak na čerstvosť zdvihol tempo');
  lim.rateLimited(t, 'discovery', 60);
  assert.ok(lim.paused() && lim.snapshot().backoff_until >= t + 60, 'pauza najmenej podľa Retry-After');
  assert.equal(lim.snapshot().learned_limit_rps, before * 0.9);
  assert.ok(lim.current < before);
  t = lim.snapshot().backoff_until + 1;
  await window(lim, 1800, true);
  assert.ok(lim.current > before * 0.75 && lim.current <= before * 0.9 + 1e-9, 'rast tempa končí na naučenom strope');
  assert.equal(w.make().snapshot().learned_limit_rps, before * 0.9, 'naučený strop prežije reštart');
  await window(lim, 7300, true);
  assert.ok(lim.snapshot().learned_limit_rps > before * 0.9, 'po 2 h bez limitu sa strop pomaly uvoľní');
}
// CDP ukončí čakanie na permit až po spustení fetch. Výsledok a meranie transportu
// prichádzajú oddelene; ani pri dvoch pracovníkoch sa pokus nesmie započítať dvakrát.
{
  const measured = world('stake', {}, {adaptive_rate: {baseline: 250}}).make();
  measured.useTransportTiming();
  function samples(wait, latency) {
    for (let i = 0; i < 60; i++) {
      t++;
      if (latency !== null) measured.recordTransportTiming(wait, latency);
      measured.observe(t - 8, 'ok', 'refresh', true);
    }
    return measured.snapshot();
  }
  const healthy = samples(7860, 140);
  assert.equal(healthy.sample_count, 60);
  assert.equal(healthy.request_latency_ms.count, 60);
  assert.equal(healthy.request_latency_ms.p95, 140);
  assert.equal(healthy.queue_wait_ms.p50, 10000);
  assert.equal(healthy.backoff_until, null);
  const missing = samples(null, null);
  assert.equal(missing.request_latency_ms.count, 0);
  assert.equal(missing.request_latency_ms.p95, null);
  assert.equal(missing.backoff_until, null);
  assert.equal(measured.current, 1, 'neúplné meranie nesmie zvýšiť tempo');
  const slowSource = samples(1, 1200);
  assert.equal(slowSource.last_adjustment.reason, 'latency');
  assert.ok(measured.paused());
}
// Chýbajúce úspešné TTFB (spadnuté spojenie alebo 429) nesmie vyradiť chybovú brzdu.
{
  const rate = world('stake').make();
  rate.useTransportTiming();
  for (let n = 0; n < 3; n++) rate.observe(t - 8, 'transient', 'refresh');
  assert.equal(rate.snapshot().request_latency_ms.count, 0);
  assert.equal(rate.snapshot().last_adjustment.reason, 'transient_errors');
  assert.equal(await rate.pace(() => false), false);
  const limited = world('tipsport').make();
  limited.useTransportTiming();
  limited.rateLimited(t, 'discovery', 90);
  assert.ok(limited.snapshot().backoff_until >= t + 90);
  assert.equal(await limited.pace(() => false), false);
}
// Súbežná 429 počas už aktívnej pauzy nesmie znova rezať current/limit ani zvyšovať strikes.
{
  const dbl = world('tipsport').make();
  dbl.rateLimited(t, 'discovery', 30);
  const snap1 = dbl.snapshot();
  assert.ok(dbl.paused());
  t += 1;
  dbl.rateLimited(t, 'discovery', 10);
  const snap2 = dbl.snapshot();
  assert.equal(dbl.current, snap1.current_rps, 'rateLimited počas pauzy nesmie znova znížiť tempo');
  assert.equal(snap2.learned_limit_rps, snap1.learned_limit_rps, 'rateLimited počas pauzy nesmie znova znížiť naučený limit');
  assert.equal(dbl.strikes, 1, 'rateLimited počas pauzy nesmie zvyšovať strikes');
  assert.equal(snap2.backoff_until, snap1.backoff_until);
  dbl.rateLimited(t, 'discovery', 120);
  const snap3 = dbl.snapshot();
  assert.equal(dbl.current, snap1.current_rps);
  assert.equal(snap3.learned_limit_rps, snap1.learned_limit_rps);
  assert.equal(dbl.strikes, 1);
  assert.ok(snap3.backoff_until >= t + 120, 'dlhšie Retry-After počas pauzy má predĺžiť pauzu');
}
// Regresia: retryAfter nesmie parsovať záporné/desatinné čísla ako dátum ani vrátiť storočia.
{
  for (const bad of ['-5', '-100', '+60', '10.5', '12.31', '', '   ', null, undefined]) {
    assert.equal(retryAfter(bad, 1000), 0, `retryAfter(${JSON.stringify(bad)}) musí byť 0`);
  }
  assert.equal(retryAfter('99999999999999999999', 1000), 86400);
  assert.equal(retryAfter('Fri, 31 Dec 9999 23:59:59 GMT', 1000), 86400);
  assert.equal(retryAfter('3600', 1000), 3600);
}
// Regresia: NaN/Infinity retry, cap, until, margin a poškodený perzistovaný stav nesmú pokaziť pacing ani otvoriť fail-open.
{
  assert.equal(rateDisabled({x_hard_max_rps: '   '}, 'x'), false);
  assert.equal(rateDisabled({x_hard_max_rps: false}, 'x'), false);
  assert.equal(rateDisabled({x_hard_max_rps: 0}, 'x'), true);
  const corrupt = world('nike', {nike_initial_rps: '  ', nike_hard_max_rps: false}, {
    adaptive_rate: {current: false, ceiling: [], backoff: 1e15, strikes: 3.7, baseline: true, limit: 'bad', limitAt: t + 99999, lastChange: -500},
  });
  const cr = new AdaptiveRate(corrupt.d, 'nike', 1, NaN, 5);
  assert.equal(cr.current, 1);
  assert.equal(cr.strikes, 3);
  assert.ok(cr.backoff <= t + 86400);
  assert.equal(cr.limit, null);
  assert.ok(cr.lastChange >= 0 && cr.lastChange <= t);
  assert.ok(cr.limitAt >= 0 && cr.limitAt <= t);
  cr.rateLimited(t, 'discovery', NaN);
  assert.equal(cr.paused(), true, 'rateLimited(NaN) musí zostať fail-closed v pauze');
  assert.ok(Number.isFinite(cr.backoff) && Number.isFinite(cr.since));
  t = cr.backoff + 1;
  for (let i = 0; i < 3; i++) cr.observe(t, 'transient', 'refresh', false, NaN);
  assert.equal(cr.paused(), true, '3× transient s NaN retry musí zostať v pauze');
  assert.ok(Number.isFinite(cr.backoff) && Number.isFinite(cr.since));
  cr.restrict(t, 'refresh', NaN, NaN);
  assert.ok(Number.isFinite(cr.current) && Number.isFinite(cr.since));
  assert.ok(Number.isFinite(cr.snapshot().utilization ?? 0) && (cr.snapshot().utilization ?? 0) >= 0);
}
// Regresia: skok hodín dozadu/dopredu nesmie zamraziť pace() ani zrušiť alebo natiahnuť backoff na hodiny.
{
  let ct = 50000, sleptMs = 0;
  const cd = {
    now: () => ct,
    sleep: async ms => { sleptMs += ms; ct += ms / 1000; },
    load: () => ({}), save: () => {},
    cfg: {nike_initial_rps: 2, nike_adaptive_ceiling_rps: 4, nike_hard_max_rps: 10, nike_rate_window_sec: 60},
  };
  const cr = new AdaptiveRate(cd, 'nike', 2, 1, 10);
  assert.equal(await cr.pace(() => false), true);
  ct -= 1800;
  sleptMs = 0;
  assert.equal(await cr.pace(() => false), true);
  assert.ok(sleptMs <= 1000, `skok hodín dozadu nesmie zablokovať pace(): sleptMs=${sleptMs}`);
  cr.observe(ct, 'transient', 'refresh', false, 10);
  assert.equal(cr.paused(), true);
  ct -= 1800;
  assert.equal(cr.paused(), true, 'skok hodín dozadu nesmie vymazať aktívnu pauzu');
  assert.ok(cr.backoff - ct <= 11, `skok hodín dozadu nesmie predĺžiť pauzu na ${cr.backoff - ct}s`);
  ct = cr.backoff + 1;
  const s0 = ct;
  for (let i = 0; i < 25; i++) { ct = s0 + 61 * (i + 1) / 25; cr.observe(ct - 0.05, 'ok', 'refresh', false); }
  const reqAt = ct;
  ct += 3600;
  cr.observe(reqAt, 'ok', 'refresh', false);
  assert.ok(cr.baseline <= 60000, 'skok hodín dopredu nesmie otráviť baseline');
}
// Regresia: zmiešané triedy payloadov (discovery 1500 ms vs refresh 100 ms aj transportTriedy 5/95..95/5)
// nesmú vyvolať falošnú pauzu na zdravých 200; skutočný spike v jednej triede (aj menšinovej) brzdiť musí.
{
  let mt = 100000, mstate = {};
  const md = {
    now: () => mt, sleep: async ms => { mt += ms / 1000; },
    load: () => mstate, save: p => { mstate = {...mstate, ...p}; },
    cfg: {nike_initial_rps: 2, nike_adaptive_ceiling_rps: 4, nike_hard_max_rps: 10, nike_rate_window_sec: 60},
  };
  const mr = new AdaptiveRate(md, 'nike', 2, 1, 10);
  for (const discPct of [5, 50, 95, 20, 80, 5]) {
    const s0 = mt;
    for (let i = 0; i < 60; i++) {
      mt = s0 + 61 * (i + 1) / 60;
      const isDisc = i < Math.round(60 * discPct / 100);
      mr.observe(mt - (isDisc ? 1.5 : 0.1), 'ok', isDisc ? 'discovery' : 'refresh', true);
    }
    assert.equal(mr.paused(), false, `zdravý mix discovery/refresh (${discPct}%) nesmie brzdiť`);
  }
  // Skutočný spike iba v rýchlej triede (refresh 100ms -> 400ms popri pomalej discovery 1500ms) MUSÍ brzdiť.
  const s1 = mt;
  for (let i = 0; i < 60; i++) {
    mt = s1 + 61 * (i + 1) / 60;
    const isDisc = i < 30;
    mr.observe(mt - (isDisc ? 1.5 : 0.4), 'ok', isDisc ? 'discovery' : 'refresh', true);
  }
  assert.equal(mr.paused(), true, 'skutočné spomalenie triedy refresh musí brzdiť aj popri pomalej discovery');
}
// R20: konfigurovateľný per-bookmaker nábeh (working_ceiling_rps, ramp_*, limit_relax_*, limit_stale_sec)
// pri zachovaní prísnej fail-closed brzdy a nedotknutej čerstvej 429 pauzy/limitu.
{
  let rt = 500_000, rstate = {
    rate_limits: [500_000 - 10 * 3600],
    adaptive_rate: {current: 0.58, ceiling: 0.58, backoff: 0, strikes: 0, limit: 0.58, limitAt: 500_000 - 300, lastChange: 500_000 - 300},
  };
  const rd = {
    now: () => rt, sleep: async ms => { rt += ms / 1000; },
    load: () => rstate, save: p => { rstate = {...rstate, ...p}; },
    cfg: {
      tipsport_initial_rps: 0.5, tipsport_hard_max_rps: 10, tipsport_working_ceiling_rps: 6,
      tipsport_adaptive_ceiling_rps: 6, tipsport_rate_window_sec: 120,
      tipsport_ramp_factor: 1.25, tipsport_ramp_add: 0.75, tipsport_ramp_windows: 1,
      tipsport_limit_relax_sec: 1800, tipsport_limit_relax_factor: 1.2, tipsport_limit_stale_sec: 21600,
    },
  };
  const rr = new AdaptiveRate(rd, 'tipsport', 0.5, 1, 10);
  assert.equal(rr.limit, null, '10 h starý limit sa uvoľní pri limit_stale_sec=21600');
  assert.equal(rr.ceiling, 6);
  const start = rt;
  while (rt - start < 28 * 60 && rr.current < 6) {
    if (!await rr.pace(() => false)) break;
    const at = rt; rt += 0.05;
    rr.observe(at, 'ok', 'refresh', true);
  }
  assert.equal(rr.current, 6, 'nábeh dosiahne pracovný strop 6 rps pod 10 rps hard cap');
  // Skutočná 429 musí okamžite brzdiť, uložiť limitSetAt a prežiť reštart v rámci < limit_stale_sec
  rr.rateLimited(rt, 'refresh', 60);
  assert.equal(rr.paused(), true);
  assert.equal(rr.limit, 5.4);
  assert.equal(rr.limitSetAt, rt);
  rt += 600;
  const restarted = new AdaptiveRate(rd, 'tipsport', 0.5, 1, 10);
  assert.equal(restarted.limit, 5.4, 'čerstvý limit (10 min < 6 h) musí prežiť reštart');
  // P2-1: zníženie working_ceiling_rps musí na reštarte orezať aj perzistovaný ceiling a current
  const loweredHigh = new AdaptiveRate({
    now: () => rt, sleep: async () => {},
    load: () => ({adaptive_rate: {current: 7.5, ceiling: 8.0, backoff: 0, strikes: 0, lastChange: rt - 60}}),
    save: () => {},
    cfg: {tipsport_initial_rps: 0.5, tipsport_hard_max_rps: 10, tipsport_working_ceiling_rps: 4.0},
  }, 'tipsport', 0.5, 1, 10);
  assert.equal(loweredHigh.ceiling, 4.0, 'perzistovaný ceiling > working_ceiling_rps sa na reštarte oreže');
  assert.equal(loweredHigh.current, 4.0, 'perzistovaný current > working_ceiling_rps sa na reštarte oreže');
  const loweredMid = new AdaptiveRate({
    now: () => rt, sleep: async () => {},
    load: () => ({adaptive_rate: {current: 2.5, ceiling: 8.0, backoff: 0, strikes: 0, lastChange: rt - 60}}),
    save: () => {},
    cfg: {tipsport_initial_rps: 0.5, tipsport_hard_max_rps: 10, tipsport_working_ceiling_rps: 4.0},
  }, 'tipsport', 0.5, 1, 10);
  assert.equal(loweredMid.ceiling, 4.0);
  assert.equal(loweredMid.current, 2.5, 'current pod novým working_ceiling_rps sa zachová');
}
console.log('adaptive-rate: izolácia, rast, brzda, obnova, trvalý stav a zákaz overené');
