// Offline replay porovnávača architektúr zberača Stake (Wave 2B vs predošlá).
// Beží BEZ siete, bez Chrome a bez zápisu do pôvodného archívu (len číta NDJSON kontraktu surebet-odds/1).
// Používa testované produkčné API oboch zberačov (`StakeCollector.run(stopped)` + AdaptiveRate/pool/plan),
// žiadny paralelný algoritmus. Vstupný "server" je SYNTETICKÝ: odpovede GraphQL sa rekonštruujú z archívu
// (kontrakt nemá surové hlavičky zápasu ani natívne číslo zápasu → id zápasu je syntetické, označené).
//
// Spustenie:
//   node tools/bet365-cdp/stake-replay.mjs --archive <ndjson> [--budget N] [--rps R] [--json] [--prev <path>]
// Bez --budget sa použije dvojnásobok "jeden priechod inventárom" (dopočítané a vypísané).
import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import assert from 'node:assert/strict';

const HERE = path.dirname(fileURLToPath(import.meta.url));

// --- argumenty ---
function arg(name, dflt = null) {
  const i = process.argv.indexOf('--' + name);
  if (i < 0) return dflt;
  const v = process.argv[i + 1];
  return v && !v.startsWith('--') ? v : true;
}
const ARCHIVE = arg('archive');
const RPS = Number(arg('rps', 1)) || 1;
const RTT = Number(arg('rtt', 0.2)) || 0.2;         // syntetické RTT stránky (s); ovplyvňuje len simulovaný čas
const JSON_OUT = !!arg('json', false);
const PREV_PATH = arg('prev');
if (typeof ARCHIVE !== 'string' || typeof PREV_PATH !== 'string') {
  throw new Error('Zadaj --archive <historický NDJSON> a --prev <absolútna cesta k stake.mjs zo základu d78cf49>.');
}
const PLAN_MODE = String(arg('plan', 'none'));      // none | all  (rovnaký plán pre oba zberače)
const PAGES = Number(arg('pages', 20)) || 20;

// --- načítanie archívu (READ-ONLY) ---
function loadInventory(file) {
  const lines = fs.readFileSync(file, 'utf8').split('\n').filter(Boolean);
  const snap = {};
  const fixtures = [];
  for (const l of lines) {
    let o; try { o = JSON.parse(l); } catch { continue; }
    if (!o || typeof o !== 'object') continue;
    if (o.kind === 'snapshot') { Object.assign(snap, o); continue; }
    if (o.id && Array.isArray(o.markets)) fixtures.push(parseFixture(o));
  }
  return {snap, fixtures};
}
const URL_RE = /\/sports\/([^/]+)\/([^/]+)\/([^/?#]+)\/([^/?#]+)/;
function parseFixture(o) {
  const m = URL_RE.exec(String(o.url || ''));
  const sportSlug = m ? m[1] : String(o.sport || '');
  const category = m ? m[2] : String(o.competition || '').split('/')[0];
  const tournament = m ? m[3] : String(o.competition || '').split('/')[1] || '';
  const slug = m ? m[4] : String(o.id);
  const tpl = new Map();   // templateExtId -> {extId,name,markets:Map(specKey->market)}
  for (const mk of o.markets) {
    const extId = String(mk.type_id ?? '');
    if (!tpl.has(extId)) tpl.set(extId, {extId, name: String(mk.name ?? ''), markets: new Map()});
    const spec = String(mk.extra && mk.extra.specifiers != null ? mk.extra.specifiers : (mk.specifiers ?? ''));
    const key = extId + '\u0000' + spec;
    if (tpl.get(extId).markets.has(key)) continue;
    tpl.get(extId).markets.set(key, {
      extId, specifiers: spec,
      outcomes: (mk.selections || []).map(s => ({
        extId: String(s.id ?? ''), name: String(s.name ?? s.id ?? ''),
        price: Number(s.price), active: s.status === 'open' && Number(s.price) > 1,
      })),
    });
  }
  return {slug, sportSlug, category, tournament, startMs: Number(o.start) * 1000, home: String(o.home || ''),
    away: String(o.away || ''), templates: tpl};
}

// --- syntetický GraphQL server (rekonštrukcia tvaru, ktorý očakávajú obe triedy) ---
function buildIndex(inv) {
  const bySport = new Map();          // sportSlug -> Map("cat/tour" -> fixtures[])
  const bySlug = new Map();           // slug -> fixture
  let n = 0;
  for (const f of inv.fixtures) {
    f.nativeId = String(9000000000000 + n);   // SYNTETICKÉ: kontrakt archívu nedrží natívne id zápasu
    f.startIso = new Date(f.startMs).toISOString();
    n++;
    if (!bySport.has(f.sportSlug)) bySport.set(f.sportSlug, new Map());
    const key = f.category + '/' + f.tournament;
    if (!bySport.get(f.sportSlug).has(key)) bySport.get(f.sportSlug).set(key, []);
    bySport.get(f.sportSlug).get(key).push(f);
    bySlug.set(f.slug, f);
  }
  return {bySport, bySlug};
}
function serverRow(f) {
  return {
    id: f.nativeId, slug: f.slug, name: f.home + ' - ' + f.away, status: 'active',
    data: {__typename: 'SportFixtureDataMatch', startTime: f.startIso, isOutright: false,
      teams: [{name: f.home, qualifier: 'home'}, {name: f.away, qualifier: 'away'}],
      competitors: [{name: f.home}, {name: f.away}]},
    group: [...f.templates.values()].map(t => ({
      name: 'main',
      templates: [{extId: numOrString(t.extId), name: t.name, markets: [...t.markets.values()].map(mk => ({
        extId: numOrString(mk.extId), status: 'active', specifiers: mk.specifiers,
        outcomes: mk.outcomes.map(o => ({extId: numOrString(o.extId), name: o.name, odds: o.price, active: !!o.active})),
      }))}],
    })),
  };
}
const numOrString = v => (/^\d+$/.test(v) ? Number(v) : v);

function serve(query, vars, idx) {
  if (query.includes('sportList')) return {data: {sportList: []}};   // inventár archívu; prázdne = žiadna nová medzera
  if (query.includes('slugFixture')) {
    const f = idx.bySlug.get(String(vars.f || '').split('/').pop());
    return {data: {slugFixture: f ? serverRow(f) : null}};
  }
  if (query.includes('slugSport')) {
    const tours = idx.bySport.get(String(vars.sport)) || new Map();
    const all = [...tours.entries()].map(([k, fxs]) => ({
      id: k, slug: k.split('/')[1], name: k.split('/')[1],
      category: {slug: k.split('/')[0], name: k.split('/')[0]}, fixtureCount: fxs.length,
    }));
    // Nový zberač číta `tournamentList` (kategória inline), starý `categoryList` → server slúži oba tvary
    // (syntetický server ignoruje selection set; reálna schéma pre každý dotaz vracia inú vetvu).
    const cats = [...new Set(all.map(t => t.category.slug))].map(cat => ({
      slug: cat, name: cat,
      tournamentList: all.filter(t => t.category.slug === cat).map(t => ({slug: t.slug, fixtureCount: t.fixtureCount})),
    }));
    const off = Number(vars.offset || 0);
    return {data: {slugSport: {tournamentList: all.slice(off, off + 300), categoryList: off ? [] : cats}}};
  }
  if (query.includes('slugTournament')) {
    const key = String(vars.category) + '/' + String(vars.tournament);
    const fxs = (idx.bySport.get(String(vars.sport)) || new Map()).get(key) || [];
    const off = Number(vars.offset || 0);
    return {data: {slugTournament: {fixtureList: fxs.slice(off, off + 50).map(serverRow)}}};
  }
  return {data: {}};
}

// --- prostredie `d` (rovnaké pre oba zberače), klientsky meria požiadavky a uploady ---
function makeEnv(idx, {budget, rps, plan, collectAll}) {
  const w = {t: 0, requests: 0, calls: [], uploads: [], say: [], stop: false, malformed: 0, state: {}};
  w.cfg = {
    stake_rps: rps, stake_workers: 1, stake_sports: [...idx.bySport.keys()], collect_all: !!collectAll,
    stake_disc_sec: 300, stake_light_sec: 300, stake_full_sec: 20, stake_all_sec: 600,
    stake_full_batch: 12, stake_pages: 1, stake_pages_ahead: 2,
    freshness_mode: 'unified_300s', candidate_ttl_sec: 300, background_reserve_share: 0.15,
  };
  w.d = {
    now: () => w.t,
    sleep: async ms => { w.t += ms / 1000; },
    upload: async item => { w.uploads.push(item); },
    plan: () => plan,
    say: m => w.say.push(String(m)),
    cfg: w.cfg,
    load: () => w.state,
    save: o => Object.assign(w.state, o),
    off: () => false,
    evalAsync: async expr => {
      let body;
      try { body = JSON.parse(JSON.parse(/body: ("(?:[^"\\]|\\.)*")/.exec(expr)[1])); }
      catch { w.malformed++; return JSON.stringify({s: -4}); }
      if (w.requests >= budget) { w.stop = true; return JSON.stringify({s: -4}); }  // rozpočet vyčerpaný
      w.calls.push({q: body.query, v: body.variables, t: w.t});
      w.requests++; w.t += RTT;
      return JSON.stringify({s: 200, t: JSON.stringify(serve(body.query, body.variables, idx))});
    },
  };
  return w;
}

// --- účtovanie potvrdení trhov/výberov z uploadov (rozdielne tvary oboch zberačov) ---
function accounting(log) {
  const markets = new Map();   // key -> {first,last,count,sport,price}
  const selections = new Map();
  const alloc = {discovery: 0, list_light: 0, list_full: 0, detail: 0};
  for (const c of log.calls) {
    const disc = c.q.includes('sportList') || c.q.includes('slugSport');
    if (disc) alloc.discovery++;
    else if (c.q.includes('slugFixture')) alloc.detail++;
    else if (c.q.includes('groups')) alloc.list_full++;
    else alloc.list_light++;
  }
  for (const up of log.uploads) {
    const data = up.data;
    if (!data || !Array.isArray(data.fx)) continue;
    const t = Number.isFinite(up.captured_at) ? up.captured_at : log.t;
    const base = data.sport + '/' + data.path + '/';
    for (const row of data.fx) {
      if (Array.isArray(row.m)) {                       // starý zberač: m = [[tpl, spec, [[sel, price], …]], …]
        for (const [tpl, spec, sels] of row.m) {
          const mk = base + row.slug + '|' + tpl + '|' + spec;
          bump(markets, mk, t, data.sport);
          for (const [sel, price] of sels) bump(selections, mk + '|' + sel, t, data.sport, price);
        }
      } else if (Array.isArray(row.group)) {            // nový zberač: group→templates→markets→outcomes
        for (const g of row.group) for (const tp of (g && g.templates) || []) for (const mk of (tp && tp.markets) || []) {
          const key = base + row.slug + '|' + (tp && tp.extId) + '|' + String(mk && mk.specifiers != null ? mk.specifiers : '');
          bump(markets, key, t, data.sport);
          for (const o of (mk && mk.outcomes) || []) bump(selections, key + '|' + (o && o.extId), t, data.sport, o && o.odds);
        }
      }
    }
  }
  return {markets, selections, alloc};
}
function bump(map, key, t, sport, price) {
  const r = map.get(key);
  if (!r) map.set(key, {first: t, last: t, count: 1, sport, price});
  else { r.last = t; r.count++; if (price != null) r.price = Number(price); }
}

// --- priehľadné perzentily a súhrn ---
function percentile(sorted, p) {
  if (!sorted.length) return null;
  const i = Math.min(sorted.length - 1, Math.max(0, Math.round((p / 100) * (sorted.length - 1))));
  return sorted[i];
}
function summarize(log, acct, budget) {
  const ages = [...acct.markets.values()].map(r => log.t - r.last).sort((a, b) => a - b);
  const recont = [...acct.markets.values()].map(r => r.count);
  const confirmed = acct.markets.size;
  return {
    requests_used: log.requests, budget,
    markets_confirmed: confirmed,
    markets_reconfirmed: recont.filter(c => c > 1).length,
    selections_confirmed: acct.selections.size,
    allocations: acct.alloc,
    per_sport: countBySport(acct.markets),
    freshness_age_p50_s: round(percentile(ages, 50)), freshness_age_p95_s: round(percentile(ages, 95)),
    simulated_seconds: round(log.t),
  };
}
function countBySport(map) {
  const out = {};
  for (const r of map.values()) out[r.sport] = (out[r.sport] || 0) + 1;
  return out;
}
const round = v => v == null ? null : Math.round(v * 100) / 100;

// --- jeden beh kolektora ---
async function runOne(name, Collector, idx, opts) {
  const log = makeEnv(idx, {...opts, plan: buildPlan(idx, opts.plan)});
  const c0 = process.cpuUsage(), m0 = process.memoryUsage(), t0 = process.hrtime.bigint();
  const col = new Collector(log.d);
  const verdict = await col.run(() => log.stop);
  const t1 = process.hrtime.bigint(), c1 = process.cpuUsage(c0), m1 = process.memoryUsage();
  const acct = accounting(log);
  const s = summarize(log, acct, opts.budget);
  s.architecture = name; s.verdict = verdict;
  s.runtime_ms = Number((t1 - t0) / 1000000n);
  s.cpu_ms = (c1.user + c1.system) / 1000;
  s.rss_delta_mb = round((m1.rss - m0.rss) / 1048576);
  s.heap_used_mb = round(m1.heapUsed / 1048576);
  s.peak_rss_mb = round(process.resourceUsage().maxRSS / 1024);
  s.collector_stat = typeof col.state === 'function' ? col.state() : null;
  s._marketKeys = [...acct.markets.keys()];
  return s;
}

// Import kolektora môže zlyhať (napr. syntax), vtedy vrátime chybu namiesto pádu celého replayu.
async function tryRun(name, modulePath, idx, opts, invMarkets) {
  let Collector;
  try {
    ({StakeCollector: Collector} = await import('file://' + modulePath));
    if (typeof Collector !== 'function') throw new Error('modul neexportuje StakeCollector');
  } catch (e) {
    return {architecture: name, error: 'import zlyhal: ' + String((e && e.message) || e), module: modulePath};
  }
  const s = await runOne(name, Collector, idx, opts);
  s.inventory_markets = invMarkets.size;
  s.inventory_covered = s._marketKeys.filter(k => invMarkets.has(k)).length;
  delete s._marketKeys;
  return s;
}

function buildPlan(idx, mode) {
  const wanted = mode === 'all' ? [...idx.bySport.keys()].flatMap(s => [...(idx.bySport.get(s).keys())].map(k => s + '|' + k)) : [];
  return {at: 1, disabled: [], wanted: {stake: wanted}};
}

// --- inventárny referenčný set (čo archív deklaruje, že existuje) ---
function inventoryKeys(idx) {
  const markets = new Set();
  for (const f of idx.bySlug.values()) for (const t of f.templates.values()) for (const mk of t.markets.values())
    markets.add(f.sportSlug + '/' + f.category + '/' + f.tournament + '/' + f.slug + '|' + t.extId + '|' + mk.specifiers);
  return markets;
}
function sweepBudget(idx) {
  let b = 0;
  for (const [sport, tours] of idx.bySport) {
    b += 1;                                   // discovery športu
    for (const fxs of tours.values()) b += Math.ceil(fxs.length / 50);  // stránky turnaja
  }
  return b;
}

// --- main ---
async function main() {
  if (!fs.existsSync(ARCHIVE)) throw new Error('archív neexistuje: ' + ARCHIVE);
  const inv = loadInventory(ARCHIVE);
  const idx = buildIndex(inv);
  const invMarkets = inventoryKeys(idx);
  const oneSweep = sweepBudget(idx);
  const budget = Number(arg('budget', 0)) || oneSweep * 2;
  const sports = [...idx.bySport.keys()];
  if (!JSON_OUT) {
    process.stdout.write(`# Stake replay (OFFLINE, syntetický server)\n`);
    process.stdout.write(`archive=${ARCHIVE}\n`);
    process.stdout.write(`fixtures(inventory)=${inv.fixtures.length} markets(inventory)=${invMarkets.size} sports=${sports.length} comps=${[...idx.bySport.values()].reduce((a, m) => a + m.size, 0)}\n`);
    process.stdout.write(`budget=${budget} (jeden priechod=${oneSweep}) rps=${RPS} rtt=${RTT}s plan=${PLAN_MODE}\n`);
    process.stdout.write(`archive coverage.declared=${JSON.stringify(inv.snap.coverage && inv.snap.coverage.declared)} complete=${inv.snap.coverage && inv.snap.coverage.complete}\n\n`);
  }

  const results = [];
  const newRun = await tryRun('new(wave2b)', path.join(HERE, 'stake.mjs'), idx, {budget, rps: RPS, plan: PLAN_MODE, collectAll: true, pages: PAGES}, invMarkets);
  results.push(newRun);

  if (fs.existsSync(PREV_PATH)) {
    results.push(await tryRun('prev(light+keep)', PREV_PATH, idx, {budget, rps: RPS, plan: PLAN_MODE, collectAll: true, pages: PAGES}, invMarkets));
  } else {
    results.push({architecture: 'prev(missing)', error: 'modul neexistuje: ' + PREV_PATH});
  }

  const out = {
    generated_at: new Date().toISOString(),
    synthetic: {
      server: 'GraphQL odpovede rekonštruované z archívu surebet-odds/1 (nie surové hlavičky)',
      fixture_native_id: 'syntetické 9e12+n; archív nedrží natívne číslo zápasu',
      group_name: "jedna skupina 'main'; archív nedrží názvy skupín",
      rtt_seconds: RTT, prices: 'z archívu, nezmenené',
    },
    missing_true_history: [
      'menovateľ ponuky Stake (všetky trhy) nie je známy – archív je podmnožina (complete=false)',
      'archív nedrží raw server hlavičky, natívne fixture id, názvy skupín ani priebeh (len posledný kontrakt)',
      'žiadna skutočná per-market história potvrdení; replay meria len potvrdenia v simulovanom behu',
      'verify (slugFixture detail) sa nespúšťa bez d.api; revalidácia kandidátov nie je v tomto replayi',
    ],
    budget, one_sweep: oneSweep, inventory_markets: invMarkets.size,
    assumptions: {
      plan: PLAN_MODE === 'all' ? 'všetky turnaje vo wanted (priorita)' : 'žiadny wanted plán; len rotácia inventárom',
      overlap_signal: 'žiadny (plan.overlap chýba → všetko unmatched/background)',
      refresh_policy: 'freshness_mode=unified_300s, candidate_ttl=300s, collect_all=true pre oba zberače',
      equal_budget: 'rovnaký počet požiadaviek (requests_used) pre oba zberače',
      rate: `rps=${RPS}, simulované RTT=${RTT}s (odhad; reálne RTT nemerané)`,
      rss_cpu: 'jeden Node proces pre oba behy; maxRSS je kumulatívny strop, cpu_ms je CPU čas behu',
    },
    results,
  };
  if (JSON_OUT) process.stdout.write(JSON.stringify(out, null, 2) + '\n');
  else printHuman(out, inv, idx);

  if (arg('check', false)) selfCheck(out, inv, idx, JSON_OUT);
}

function printHuman(out, inv, idx) {
  const hdr = ['architecture', 'req', 'mkt_conf', 'mkt_reconf', 'sel', 'disc', 'light', 'full', 'p50_age', 'p95_age', 'sim_s', 'rt_ms', 'cpu_ms', 'peak_rss_mb'];
  const rows = out.results.map(r => r.error ? [r.architecture, r.error] : [
    r.architecture, r.requests_used, r.markets_confirmed, r.markets_reconfirmed, r.selections_confirmed,
    r.allocations.discovery, r.allocations.list_light, r.allocations.list_full,
    r.freshness_age_p50_s, r.freshness_age_p95_s, r.simulated_seconds, r.runtime_ms, r.cpu_ms, r.peak_rss_mb,
  ]);
  process.stdout.write(hdr.join('\t') + '\n');
  for (const r of rows) process.stdout.write(r.join('\t') + '\n');
  process.stdout.write('\n# Pozn.: architektúry sú simulácia na syntetickom serveri; nový zberač = collect-all (bez KEEP).\n');
  process.stdout.write('# verify/detail sa nespúšťa (chýba d.api). CPU/RSS je v zdieľanom Node procese (maxRSS je kumulatívny strop).\n');
}

// Rozpočet oboch skutočne vykonaných behov musí byť porovnateľný; chyba importu nie je úspešný replay.
function selfCheck(out, inv, idx, quiet = false) {
  const say = m => { if (!quiet) process.stdout.write(m); };
  const n = out.results.find(r => r.architecture.startsWith('new'));
  assert.ok(n, 'chýba výsledok nového zberača');
  for (const r of out.results) {
    assert.ok(!r.error, r.error);
    assert.equal(r.requests_used, out.budget, 'rozdielny rozpočet: ' + r.architecture);
  }
  assert.ok(n.requests_used <= out.budget, 'nový zberač prekročil rozpočet');
  assert.ok(out.inventory_markets > 0, 'inventár prázdny');
  assert.ok(n.markets_confirmed <= out.inventory_markets, 'potvrdené trhy prevyšujú inventár');
  if (out.budget >= out.one_sweep) assert.ok(n.markets_confirmed > 0, 'nový zberač nepotvrdil žiadny trh (validRow/identita?)');
  say('\nself-check OK (nový zberač potvrdil ' + n.markets_confirmed + '/' + out.inventory_markets + ' trhov v rozpočte ' + n.requests_used + ')\n');
}

main().catch(e => { process.stderr.write('stake-replay zlyhal: ' + (e && e.stack || e) + '\n'); process.exit(1); });
