// Plánovací stav Tipsportu: dynamický katalóg (športy, deklarované pohľady, zápasy), registry
// v3 pohľadov a výber ďalšej práce. Žiadne pevné zoznamy športov ani pohľadov – všetko sa učí
// zo zoznamových odpovedí; operátor vie povoliť diagnostickú sondu nedeklarovaného pohľadu.
import {parseStart, catalogueOf, listScan, detailScan, looksSrl} from './tipsport-cells.mjs';
import {overlapFactor, overlapSnapshot, overlapTier, priorityScore} from './overlap.mjs';

const num = v => typeof v === 'number' && Number.isFinite(v) ? v : null;

// Kapacitne závislé ciele detailu podľa času do štartu (hodiny -> cieľový interval v sekundách).
// Prevedené z doloženého zberača (60/120/600/1800 s do 1/3/12/48 h); nie sú to garancie TTL.
export const DEFAULT_DETAIL_TARGETS = [[1, 60], [3, 120], [12, 600], [48, 1800]];
export const FAR_TARGET_SEC = 3600;                 // za 48 h horizontom: len voľná kapacita

export function targetFor(startInSec, targets = DEFAULT_DETAIL_TARGETS) {
  const h = startInSec / 3600;
  for (const [lim, sec] of targets) if (h < lim) return sec;
  return FAR_TARGET_SEC;
}

export class MatchBook {
  constructor() { this.matches = new Map(); }       // id -> záznam
  get(id) { return this.matches.get(String(id)); }
  // Nové pozorovanie zápasu zo zoznamu/pohľadu. Nikdy nemaže staršie údaje horším záznamom;
  // chýbajúce polia nullového pozorovania nenenulujú známe.
  observe(id, patch, now) {
    id = String(id);
    const cur = this.matches.get(id) || {id, firstSeen: now};
    for (const [k, v] of Object.entries(patch)) if (v !== null && v !== undefined) cur[k] = v;
    cur.lastSeen = now;
    this.matches.set(id, cur);
    return cur;
  }
  forget(id) { this.matches.delete(String(id)); }
  all() { return this.matches.values(); }
  get size() { return this.matches.size; }
  prune(now) {
    for (const [id, m] of this.matches) {
      const start = num(m.start);
      if (start !== null && start < now - 7200) this.matches.delete(id);        // 2 h po štarte je prematch mŕtvy
      else if ((m.lastSeen || 0) < now - 7 * 86400) this.matches.delete(id);
    }
  }
}

// Stav jedného v3 pohľadu: pokusy/štarty/dokončenia, výnos a diagnóza.
// Tri oddelené diagnózy: `zero` (odpoveď sa vrátila, ale bez riadkov – ponuka/schéma/parser
// nerozlíšitelné bez servera), `unsupported` (server pohľad odmietol: 4xx alebo ho katalóg
// viac nedeklaruje), `unavailable` (transport/upstream zlyhal). Posledné dve nesmú zamaskovať prvú.
export class ViewBook {
  constructor(cfg = {}) {
    this.views = new Map();                          // matchView -> záznam
    this.zeroStreakLimit = Math.max(1, Math.floor(num(cfg.zeroStreakLimit) ?? 5));
    this.slowFactor = Math.max(2, num(cfg.slowFactor) ?? 6);
    this.unsupportedFactor = Math.max(this.slowFactor, num(cfg.unsupportedFactor) ?? 12);
    // Pohľad s menej otvorenými bunkami než bežný detail (~125) potvrdzuje menej za požiadavku:
    // obnovuje sa úmerne zriedkavejšie (najviac slowFactor ×), uvoľnená kapacita ide detailom.
    this.lowYieldCells = Math.max(0, num(cfg.lowYieldCells) ?? 100);
    this.knownTargetsLimit = Math.max(100, Math.floor(num(cfg.knownTargetsLimit) ?? 20000));
  }
  get(view) {
    let v = this.views.get(view);
    if (!v) {
      v = {view, state: 'active', refreshAt: 0, attemptAt: 0, startedAt: 0, completedAt: 0,
        attempts: 0, starts: 0, completions: 0, failures: 0,
        rows: 0, cells: 0, openCells: 0, zeroStreak: 0, lastRowsAt: 0, lastOpenAt: null, unsupportedSince: 0, unavailableSince: 0,
        declaredSports: new Set(), coveredMatches: new Set(), knownTargets: new Map()};
      this.views.set(view, v);
    }
    return v;
  }
  declare(view, sportIds, now) {                     // katalóg: šport deklaruje pohľad
    const v = this.get(view);
    let changed = false;
    for (const id of sportIds) if (!v.declaredSports.has(id)) { v.declaredSports.add(id); changed = true; }
    if (v.state === 'unsupported' && changed) v.unsupportedSince = v.unsupportedSince || now;
    return v;
  }
  undeclaredSports(view, ids, now) {                 // šport prestáva pohľad deklarovať -> pomalšia kontrola, nie vymazanie histórie
    const v = this.get(view);
    for (const id of ids) v.declaredSports.delete(id);
    if (!v.declaredSports.size && v.state === 'active') { v.state = 'unsupported'; v.unsupportedSince = now; }
  }
  // Presné natívne ID pozorované v odpovedi tohto pohľadu: dôkaz, že ďalšia požiadavka toho istého
  // pohľadu vie potvrdiť čakajúci exact (fragment však nikdy nedokazuje absenciu).
  recordTargets(view, now, entries) {
    const v = this.get(view);
    for (const e of entries || []) {
      if (!e || e.fixtureId === null || e.fixtureId === undefined) continue;
      const fid = String(e.fixtureId);
      let rec = v.knownTargets.get(fid);
      if (!rec) { rec = {events: new Set(), opps: new Map(), at: now}; v.knownTargets.set(fid, rec); }
      if (e.eventId !== null && e.eventId !== undefined) rec.events.add(String(e.eventId));
      if (e.oppId !== null && e.oppId !== undefined) rec.opps.set(String(e.oppId), e.eventId === null || e.eventId === undefined ? null : String(e.eventId));
      rec.at = now;
    }
    // Ohraničenie: známe presné ID sú vyrovnávacia pamäť, nie trvalý rast.
    while (v.knownTargets.size > this.knownTargetsLimit) v.knownTargets.delete(v.knownTargets.keys().next().value);
  }
  knownTargetsFor(view, fixtureId) {
    return this.views.get(view)?.knownTargets.get(String(fixtureId)) || null;
  }
  begin(view, now) {
    const v = this.get(view);
    v.attempts++; v.attemptAt = now; v.startedAt = now; v.starts++;
    return v;
  }
  // outcome: 'ok' | 'zero' | 'http4xx' | 'unavailable' | 'unparseable' | 'suspended'
  // Pri 'ok' sa rozlišuje: žiadne natívne riadky (`zero`), riadky ale chýbajúca žiadaná záložka/štruktúra
  // (`shape`), riadky so všetkým zatvoreným (`closed`) a použiteľné otvorené bunky (`active`).
  // `lastOpenAt` je posledné pozorovanie s otvorenými bunkami (null ak nikdy); oddelené od `completedAt`.
  finish(view, outcome, now, scan = null) {
    const v = this.get(view);
    v.completions++; v.completedAt = now; v.refreshAt = now;
    if (outcome === 'ok') {
      v.rows = scan ? scan.rows : 0;
      v.cells = scan ? scan.cells : 0;
      v.openCells = scan ? scan.openCells : 0;
      if (v.openCells > 0) {
        v.zeroStreak = 0; v.lastRowsAt = now; v.lastOpenAt = now;
        if (v.state !== 'active') v.state = 'active';
        v.unsupportedSince = 0; v.unavailableSince = 0;
      } else if (scan && scan.shapeMissing) {
        v.zeroStreak = 0;
        if (v.state !== 'shape') { v.state = 'shape'; v.unsupportedSince = now; }
      } else if (v.rows > 0) {
        // riadky existujú, ale všetky bunky zatvorené/neplatné: diagnosticky pomalá kadencia
        v.zeroStreak = 0; v.lastRowsAt = now;
        if (v.state !== 'closed') { v.state = 'closed'; v.unsupportedSince = now; }
      } else {
        v.zeroStreak++;
        if (v.zeroStreak >= this.zeroStreakLimit && v.state === 'active') v.state = 'zero';
      }
    } else if (outcome === 'zero') {
      v.rows = 0; v.zeroStreak++;
      if (v.zeroStreak >= this.zeroStreakLimit && v.state === 'active') v.state = 'zero';
    } else if (outcome === 'http4xx') {
      if (v.state !== 'unsupported') { v.state = 'unsupported'; v.unsupportedSince = now; }
    } else if (outcome === 'unparseable') {
      // 200, ale telo nie je očakávaná štruktúra: oddelené od transportného zlyhania aj od blokácie
      if (v.state !== 'unparseable') { v.state = 'unparseable'; v.unsupportedSince = now; }
    } else if (outcome === 'suspended') {
      // prístup odmietnutý (401/403/429/challenge): diagnóza blokácie, nie nepodporovaný pohľad
      if (v.state !== 'suspended') { v.state = 'suspended'; v.unsupportedSince = v.unsupportedSince || now; }
    } else {
      v.failures++;
      if (v.state === 'active') { v.state = 'unavailable'; v.unavailableSince = now; }
    }
    return v;
  }
  cadence(view, baseSec) {
    const v = this.get(view);
    if (v.state === 'suspended') return baseSec * this.unsupportedFactor * 2;
    if (v.state === 'unsupported' || v.state === 'unparseable') return baseSec * this.unsupportedFactor;
    if (v.state === 'zero' || v.state === 'closed' || v.state === 'shape') return baseSec * this.slowFactor;
    if (v.state === 'unavailable') return baseSec * 2;
    if (v.openCells > 0 && v.openCells < this.lowYieldCells) return baseSec * Math.min(this.slowFactor, this.lowYieldCells / v.openCells);
    return baseSec;
  }
  due(view, now, baseSec) {
    const v = this.get(view);
    return now - v.refreshAt >= this.cadence(view, baseSec);
  }
  summary(now) {
    const out = {};
    for (const v of this.views.values()) {
      out[v.view] = {state: v.state, rows: v.rows, open_cells: v.openCells, zero_streak: v.zeroStreak,
        age: v.refreshAt ? Math.round(now - v.refreshAt) : -1,
        last_open_age: v.lastOpenAt != null ? Math.round(now - v.lastOpenAt) : null,
        attempts: v.attempts, completions: v.completions, declared_sports: v.declaredSports.size};
    }
    return out;
  }
}

// Výber ďalšej práce. Vstupy sú čisto dáta; žiadny vedľajší efekt.
// lanes: verifyFixtures (Set id, okamžitá priorita z C4), hot/boost/overlap/wanted z plánu brány.
export function planNext({
  now, matches, views, discovery, verifyFixtureIds = new Set(), verifyTargets = new Map(),
  plan = null, cfg = {},
}) {
  // 1. discovery je splatná, keď katalóg nemáme alebo je starší než cieľ.
  const discSec = Math.max(15, num(cfg.discoverySec) ?? 60);
  const discoveryDue = !discovery.complete || (now - discovery.finishedAt) >= discSec;
  const discoverJob = discoveryDue && now >= (discovery.incompletePauseUntil || 0);

  // 2. pohľady: len deklarované v katalógu (alebo operátorom explicitne povolená diagnostická sonda),
  // pokrytie prioritných zápasov určuje poradie.
  const snap = overlapSnapshot(plan, 'tipsport');
  const tierOf = id => overlapTier(snap, String(id));
  const hot = new Set();
  const p = plan || {};
  if (p.at && now - p.at < 60) for (const id of (p.hot && p.hot.tipsport) || []) hot.add(String(id));
  for (const id of snap.boostSet || []) hot.add(String(id));
  const wanted = new Set((((p.wanted || {}).tipsport) || []).map(String));

  const viewBase = Math.max(30, num(cfg.viewSec) ?? 180);
  // Kanonický server multiplier (verified-only, rodiny trhov v cene; boost aj pri stale) –
  // zaisťuje overlapFactor centrálne, žiadna duplicitná tier matematika.
  const multi = id => overlapFactor(snap, String(id));
  const cap = v => Math.min(16, v);

  const demandOf = id => {
    const t = tierOf(id);
    const base = t === 'active_arb' ? 8 : t === 'high_overlap' ? 4 : t === 'overlap' ? 2 : (hot.has(id) ? 4 : wanted.has(id) ? 1 : 0);
    const m = multi(id);
    return cap(m < 1 ? Math.max(base, 1) / m : base);   // overený vysoký dopyt aj mimo tier/hot
  };
  const candidates = [];
  for (const v of views.views.values()) {
    if (!views.due(v.view, now, viewBase)) continue;
    if (!v.declaredSports.size && !cfg.diagnosticProbe) continue;
    // poradie z REÁLNEHO pokrytia (coveredMatches/knownTargets) váženého zdieľaným multiplierom,
    // nie z hypotetického počtu zápasov v športe; neznámy pohľad dostane ohraničený discovery bonus.
    let demand = 0;
    const seen = new Set([...(v.coveredMatches || []), ...v.knownTargets.keys()]);
    for (const fid of seen) {
      const fixture = matches.get(fid);
      if (fixture?.absent || fixture?.srl || (Number.isFinite(fixture?.start) && fixture.start <= now)) continue;
      demand += demandOf(fid) * (Number.isFinite(fixture?.start) && fixture.start - now <= 3600 ? 1.5 : 1);
    }
    const unprobed = v.completions === 0;
    const dataAge = Math.min(86400, Math.max(0, v.lastRowsAt ? now - v.lastRowsAt : now - (v.refreshAt || 0)));
    // Počet otvorených buniek patrí poslednej odpovedi; nedeliť ho počtom historických pokusov.
    const score = demand + (unprobed ? 1 : 0) + dataAge / 86400 + v.openCells * 0.05;
    candidates.push({view: v.view, demand, cover: seen.size, score, unprobed, sportIds: [...v.declaredSports],
      zero: v.state === 'zero', declared: v.declaredSports, known: v.knownTargets});
  }
  // Presné pokrytie čakajúceho exact: pohľad musí mať pozorované presné (eventId/oppId) z požiadavky
  // v TOM istom športe (knownTargets je zaznamenané z reálnej odpovede). Deklarovaný šport nestačí.
  for (const c of candidates) {
    c.verify = [];
    for (const [fid, t] of verifyTargets) {
      const rec = c.known.get(String(fid));
      if (!rec) continue;
      if ([...t.opps].some(o => rec.opps.has(String(o))) || [...t.events].some(e => rec.events.has(String(e)))) c.verify.push(String(fid));
    }
  }
  candidates.sort((a, b) =>
    (b.verify.length - a.verify.length) || (b.score - a.score) || ((a.unprobed ? 1 : 0) - (b.unprobed ? 1 : 0)) || (a.view < b.view ? -1 : 1));

  // 3. detaily: splatné podľa veku vlastného detailu voči efektívnemu cieľu (horizont × vrstva).
  // Všetky budúce zápasy ostávajú spôsobilé (aj jediná tabuľka); vzdialené len nesmú preplniť rozpočet.
  const neverShare = Math.min(0.8, Math.max(0, num(cfg.neverShare) ?? 0.25));
  const bgShare = Math.min(0.8, Math.max(0, num(cfg.backgroundShare) ?? 0.15));
  const farShare = Math.min(1, Math.max(0, num(cfg.farShare) ?? 0.33));
  const targets = Array.isArray(cfg.detailTargets) && cfg.detailTargets.length ? cfg.detailTargets : DEFAULT_DETAIL_TARGETS;

  const due = [];
  for (const m of matches.all()) {
    if (m.srl || m.absent) continue;
    const start = num(m.start);
    const startIn = start !== null ? start - now : Infinity;
    if (start !== null && startIn < -300) continue;
    if ((m.detailBackoffUntil || 0) > now) continue;
    const tier = tierOf(m.id);
    const isHot = hot.has(m.id);
    const baseTarget = startIn >= 0 && startIn !== Infinity ? targetFor(startIn, targets) : FAR_TARGET_SEC;
    let eff = baseTarget * multi(m.id);   // zdieľaný kanonický multiplier skracuje cieľ (verified-only)
    if (isHot) eff = Math.min(eff, 30);
    eff = Math.max(15, eff);
    const age = m.detailAt ? now - m.detailAt : Infinity;
    if (age < eff) continue;
    // Nikdy nečítaný detail je zálohový dopĺňač (hlavné trhy už potvrdzujú pohľady): počíta sa ako
    // dvojnásobne zmeškaný, nie nekonečne – inak po každom novom zbere ~100 min vytláča blízke zápasy.
    // Pokrok dopĺňania drží neverShare v pickDetail.
    const score = priorityScore(snap, m.id, {ageSec: m.detailAt ? Math.min(age, 1e7) : 2 * eff, targetSec: eff, startInSec: startIn})
      * (wanted.has(m.id) ? 1.5 : 1) * (isHot ? 2 : 1);
    due.push({id: m.id, score, tier, never: !m.detailAt, startIn, start: start ?? Infinity,
      far: startIn === Infinity || startIn > (targets.at(-1) || [48, 1800])[0] * 3600});
  }
  // wanted zápasy, ktoré katalóg (zatiaľ) nepozná – dostanú rovnakú šancu ako neprečítané.
  for (const id of wanted) {
    if (matches.get(id) || due.some(x => x.id === id) || verifyFixtureIds.has(id) || verifyTargets.has(String(id))) continue;
    due.push({id, score: 3, tier: 'unmatched', never: true, startIn: Infinity, start: Infinity, far: false, unknown: true});
  }
  due.sort((a, b) => (b.score - a.score) || (a.start - b.start) || (a.id < b.id ? -1 : 1));

  return {discoverJob, viewJobs: candidates, detailJobs: due,
    verifyFixtureIds, shares: {neverShare, bgShare, farShare}, tierOf, hot, wanted, snapshot: snap};
}

// Poradie v detailnom lane s rezervami: z posledných `window` volieb musí byť aspoň podiel
// never-read a aspoň podiel nespárovaných (unmatched), inak sa zvolí najlepší kandidát tej skupiny.
// Far lane má strop podielu – pri preplnení čaká na voľnú kapacitu.
export function pickDetail(detailJobs, history, {neverShare, bgShare, farShare}, window = 20) {
  if (!detailJobs.length) return null;
  const recent = history.slice(-window);
  const ratio = pred => recent.length ? recent.filter(pred).length / recent.length : 0;
  const isNever = j => j.never, isUnmatched = j => j.tier === 'unmatched', isFar = j => j.far;
  if (ratio(isNever) < neverShare) {
    const j = detailJobs.find(x => x.never);
    if (j) return j;
  }
  if (ratio(isUnmatched) < bgShare) {
    const j = detailJobs.find(x => x.tier === 'unmatched');
    if (j) return j;
  }
  const near = detailJobs.filter(j => !j.far);
  const far = detailJobs.filter(j => j.far);
  // vzdialené dostanú rezervný podiel, keď existujú blízke; keď ostali len vzdialené, kapacita by inak ležala
  if (near.length && far.length && ratio(isFar) < farShare) return far[0];
  return near[0] || far[0] || null;
}

// Férovosť lane-ov: discovery (nové zápasy) aj detail (backfill) si držia podiel z posledných `window`
// volieb, takže nevyhladujú pri záplave verify/pohľadov; rezerva sa zapne až po naplnení okna.
export function pickLane(avail, history, {discoveryShare = 0.2, backfillShare = 0.25, window = 12} = {}) {
  const recent = history.slice(-window);
  if (recent.length >= window) {
    const frac = lane => recent.filter(x => x === lane).length / recent.length;
    if (avail.discovery && frac('discovery') < discoveryShare) return 'discovery';
    if (avail.detail && frac('detail') < backfillShare) return 'detail';
  }
  for (const lane of ['verify', 'discovery', 'view', 'detail']) if (avail[lane]) return lane;
  return null;
}

// Registrácia pozorovania zoznamu do katalógu; vráti štatistiku pre telemetriu.
// complete: či pass skončil s nextPage=false. Neúplný pass NIKDY neodstráni zápasy.
export function ingestList(data, now, matches, views, catalogue, {complete}) {
  const scan = listScan(data);
  const cat = catalogueOf(data);
  const stats = {sports: 0, matchesNew: 0, matches: 0, srl: 0, viewsDeclared: 0};
  const declaredByView = new Map();
  for (const [sid, s] of cat) {
    stats.sports++;
    catalogue.sports.set(sid, {id: sid, name: s.name, declaredTotal: s.declaredTotal, at: now});
    for (const view of s.views) {
      stats.viewsDeclared++;
      if (!declaredByView.has(view)) declaredByView.set(view, new Set());
      declaredByView.get(view).add(sid);
    }
  }
  for (const [view, ids] of declaredByView) views.declare(view, ids, now);
  const seenIds = new Set();
  for (const m of scan.matches) {
    seenIds.add(m.id);
    const start = parseStart(typeof m.match.dateClosed === 'string' ? m.match.dateClosed : null);
    const srl = looksSrl(m.competition, m.match.nameFull, m.match.competition);
    if (srl) stats.srl++;
    const existed = matches.get(m.id);
    if (!existed) stats.matchesNew++;
    matches.observe(m.id, {
      sportId: m.sportId, sportName: m.sportName, competition: m.competition,
      competitionId: num(m.match.competitionId), competitionAnnualId: num(m.match.competitionAnnualId),
      name: typeof m.match.nameFull === 'string' ? m.match.nameFull : null,
      home: typeof m.match.participantHome === 'string' ? m.match.participantHome : null,
      away: typeof m.match.participantVisiting === 'string' ? m.match.participantVisiting : null,
      start, url: typeof m.match.url === 'string' ? m.match.url : null,
      countTables: num(m.match.countEventTables), listAt: now, srl, absent: false,
    }, now);
    stats.matches++;
  }
  return {scan, stats, seenIds, complete};
}

// Pozorovanie detailu: aktualizuje vek a štruktúru zápasu v katalógu.
export function ingestDetail(data, now, matches) {
  const scan = detailScan(data);
  if (!scan || scan.id === null) return null;
  matches.observe(scan.id, {
    detailAt: now, countTables: scan.tables || undefined, superSportId: scan.superSportId ?? undefined,
    competitionId: scan.competitionId ?? undefined,
    name: scan.name, url: scan.url, start: scan.start, inLive: scan.inLive,
  }, now);
  return scan;
}

// Zmierenie katalógu po ÚPLNOM discovery passe: pohľad, ktorý už žiadny šport nedeklaruje, prejde
// do pomalšej diagnostickej kadencie (unsupported) – nie do vymazania. Zavolá sa len pri complete passe.
export function reconcileViews(views, now) {
  for (const v of views.views.values()) {
    if (!v.declaredSports.size && v.state === 'active') { v.state = 'unsupported'; v.unsupportedSince = v.unsupportedSince || now; }
  }
}
