// Plánovací stav Tipsportu: dynamický katalóg (športy, deklarované pohľady, zápasy), registry
// v3 pohľadov a výber ďalšej práce. Žiadne pevné zoznamy športov ani pohľadov – všetko sa učí
// zo zoznamových odpovedí; operátor vie povoliť diagnostickú sondu nedeklarovaného pohľadu.
import {parseStart, looksSrl} from './tipsport-cells.mjs';
import {overlapFactor, overlapSnapshot, overlapTier, priorityScore, refreshPriority} from './overlap.mjs';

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
  plan = null, cfg = {}, notFoundIds = null, budgetRps = null,
}) {
  // 1. discovery je splatná, keď katalóg nemáme alebo je starší než cieľ.
  const discSec = Math.max(15, num(cfg.discoverySec) ?? 60);
  const discoveryDue = !discovery.complete || (now - discovery.finishedAt) >= discSec;
  const discoverJob = discoveryDue && now >= (discovery.incompletePauseUntil || 0);

  // 2. pohľady: len deklarované v katalógu (alebo operátorom explicitne povolená diagnostická sonda),
  // pokrytie prioritných zápasov určuje poradie.
  const snap = overlapSnapshot(plan, 'tipsport');
  const p = plan || {};
  // C4 relikvie: starý plán (>60 s) neposkytuje hot/boost/vrstvy ani prekrytia – ani zo snapshotu
  // označeného stale=false. Cieľový multiplier zostáva kanonický (serverový, boost aj pri stale),
  // ale PRIORITNÉ TRIEDY a boost tier sa zo starého plánu nikdy neodvodzujú.
  const planFresh = Number.isFinite(p.at) && Math.abs(now - p.at) <= 60;
  const snapUse = snap.stale || !planFresh ? {...snap, stale: true, fixtures: {}, boostSet: new Set()} : snap;
  const tierOf = id => overlapTier(snapUse, String(id));
  // Prioritné triedy používajú VÝHRADNE overenú identitu (`verified_*` provenance z plánu brány).
  // Heuristické prekrytie (active_arb_candidate, diagnostické zhody, boost) zrýchľuje obnovu cez
  // kanonický multiplier, ale NIKDY netvorí triedu "verified" – hint nie je dôkaz prekrytia dvoch kníh.
  const verifiedOf = id => {
    const entry = snapUse.fixtures && snapUse.fixtures[String(id)];
    return !!(entry && String(entry.identity_provenance || '').startsWith('verified_') && Number(entry.bookmaker_count || 0) >= 2);
  };
  const hot = new Set();
  if (planFresh) for (const id of (p.hot && p.hot.tipsport) || []) hot.add(String(id));
  for (const id of snapUse.boostSet || []) hot.add(String(id));
  const wanted = new Set((((p.wanted || {}).tipsport) || []).map(String));

  // Plánovací signál brány: rows[fid] = [ek, dk, bk, exp, dd, mk] (počty použiteľných trhov, splatné kľúče,
  // bulk-obnoviteľné, epoch najbližšej expirácie, len-detail, zaznamenané trhy čakajúce na prvé detailne
  // prečítanie od witnessu – 6. prvok je voliteľný, starší producent ho neposiela) a
  // views[matchView] = [v3_bunky, v3_splatné, v2_bunky]. Zdroj: klasifikácia brány. Bez fragmentu signál
  // NEEXISTUJE – žiadne domýšľanie z výnosu pohľadov ani posledných hodnôt; poradie ostáva neutrálne.
  const schedRaw = planFresh ? p.scheduling?.tipsport : null;
  const schedRows = schedRaw && typeof schedRaw.rows === 'object' && schedRaw.rows ? schedRaw.rows : null;
  const nativeDue = schedRaw?.native_due;
  const schedViews = schedRaw && typeof schedRaw.views === 'object' && schedRaw.views ? schedRaw.views : null;
  const rowOf = id => {
    const r = schedRows && schedRows[String(id)];
    return Array.isArray(r) && r.length >= 5 ? {ek: num(r[0]) ?? 0, dk: num(r[1]) ?? 0, bk: num(r[2]) ?? 0,
      exp: num(r[3]), dd: num(r[4]) ?? 0, mk: r.length >= 6 ? num(r[5]) ?? 0 : 0} : null;
  };
  // Hodiny plánu sú na bráne: expirácie sa preložia na hodiny zberača cez p.at (približná zhoda hostov
  // – rovnaký kompromis ako hot/gating; odchýlka sekúnd je oproti 120 s horizontu zanedbateľná).
  const planEpoch = num(p.at);
  const clockShift = planEpoch !== null ? now - planEpoch : 0;
  // Nikdy nepotvrdený splatný kľúč (dk>0 bez expirácie, lebo potvrdenie neexistuje) je naliehavejší
  // než čokoľvek so známou expiráciou – preto lead -Infinity, nie null (null = žiadna informácia).
  const expiryLead = row => !row ? null : row.exp !== null ? row.exp + clockShift - now : (row.dk > 0 ? -Infinity : null);
  // Cena z pohľadu nie je dôkaz prečítania detailu. Signál mení iba rezervu prvého čítania.
  const structures = planFresh ? p.structure?.tipsport : null;
  const gatewayRead = id => {
    const recorded = structures?.[id];
    return recorded?.identity === 'ok' && recorded.detail_since_restart === true;
  };

  const viewBase = Math.max(30, num(cfg.viewSec) ?? 180);
  const discoveryFresh = !!(discovery.complete && Number.isFinite(discovery.finishedAt) && (now - discovery.finishedAt) < discSec * 2);
  const junkCadence = num(cfg.junkViewSec) ?? Math.max(views.slowFactor, 10) * viewBase;
  const hasBudget = typeof budgetRps === 'number' && Number.isFinite(budgetRps) && budgetRps > 0;
  // Pri aktívnom rozpočte tempa (produkčný AdaptiveRate): veľké natívne v3 pohľady (>=200 otvorených
  // buniek/req > ~192 buniek jedného detailu) sa obnovujú v 240 s kadencii pod ohraničeným podielom
  // rozpočtu (<=12 %), aby prvá sonda neponechávala tisíce expirovaných trhov a pritom nemohli vycicať
  // detailný ani klasifikovaný rozpočet. Bez budgetRps ostáva prísne provenJunk správanie nezmenené.
  const highYieldMinCells = Math.max(50, num(cfg.highYieldViewCells) ?? 200);
  const highYieldSec = Math.max(viewBase, num(cfg.highYieldViewSec) ?? 240);
  const highYieldShare = Math.min(0.20, Math.max(0, num(cfg.highYieldViewShare) ?? 0.12));
  const highYieldViews = new Set();
  if (hasBudget && schedViews && highYieldShare > 0) {
    const hyMaxRps = budgetRps * highYieldShare;
    const hyPool = [];
    for (const v of views.views.values()) {
      if (!v.declaredSports.size && !cfg.diagnosticProbe) continue;
      if (v.state !== 'active' || v.completions <= 0 || v.openCells < highYieldMinCells) continue;
      const sv = schedViews[v.view];
      const v3c = Array.isArray(sv) ? num(sv[0]) ?? 0 : 0;
      const v3d = Array.isArray(sv) ? num(sv[1]) ?? 0 : 0;
      const v2c = Array.isArray(sv) ? num(sv[2]) ?? 0 : 0;
      const meas = v3c * 0.6 + v3d * 3 + v2c * 0.15;
      if (meas > 0) continue;
      if (v.view === 'WINNER_WHOLE_MATCH' && discoveryFresh && v3c === 0) continue;
      hyPool.push(v);
    }
    hyPool.sort((a, b) => (b.openCells - a.openCells) || (a.view < b.view ? -1 : 1));
    let hyRps = 0;
    const cost = 1 / highYieldSec;
    for (const v of hyPool) {
      if (hyRps + cost > hyMaxRps + 1e-9) break;
      highYieldViews.add(v.view);
      hyRps += cost;
    }
  }
  // Kanonický server multiplier (verified-only, rodiny trhov v cene; boost aj pri stale) –
  // zaisťuje overlapFactor centrálne, žiadna duplicitná tier matematika.
  const multi = id => overlapFactor(snapUse, String(id));
  const cap = v => Math.min(16, v);

  const demandOf = id => {
    const t = tierOf(id);
    const base = t === 'active_arb' ? 8 : t === 'high_overlap' ? 4 : t === 'overlap' ? 2 : (hot.has(id) ? 4 : 0);
    const m = multi(id);
    return cap(m < 1 ? Math.max(base, 1) / m : base);   // overený vysoký dopyt aj mimo tier/hot (nie surové wanted)
  };
  let rawViewRps = 0;
  const candidates = [];
  for (const v of views.views.values()) {
    if (!v.declaredSports.size && !cfg.diagnosticProbe) continue;
    // Výnos pohľadu sa skóruje LEN z meranej klasifikácie brány: v3 bunky/splatné kľúče sú merané
    // z reálnych v3 fetchov toho pohľadu (plná váha), v2 bunky sú slabý dôkaz prítomnosti v riadkoch
    // zoznamu (štvrtinová váha). Surový počet otvorených buniek odpovede (vrátane pre arbitráž
    // nepoužiteľných) sa do skóre nikdy nepočíta – vysoký natívny výnos nie je dôkaz použiteľnosti.
    const sv = schedViews && schedViews[v.view];
    const v3cells = Array.isArray(sv) ? num(sv[0]) ?? 0 : 0;
    const v3due = Array.isArray(sv) ? num(sv[1]) ?? 0 : 0;
    const v2cells = Array.isArray(sv) ? num(sv[2]) ?? 0 : 0;
    const measured = v3cells * 0.6 + v3due * 3 + v2cells * 0.15;
    // Redundantný WINNER_WHOLE_MATCH v3/offer pri čerstvom v2/offer (ktorý už tú istú záložku obnovuje)
    // a nulovom v3 výnose: neposielaj duplicitný 3 MB pohľad.
    if (schedViews && v.view === 'WINNER_WHOLE_MATCH' && discoveryFresh && v3cells === 0) continue;
    const isHighYieldBulk = highYieldViews.has(v.view);
    // Dokázaný junk: so signálom brány má pohľad minimálne jednu dokončenú odpoveď a meraný použiteľný
    // výnos je nula. Dopyt pokrytých zápasov ho nesmie držať v rýchlej kadencii – inak ~50 nulových
    // pohľadov spáli väčšinu rozpočtu. Taký pohľad ide do pomalej diagnostickej kadencie (>=1800 s);
    // akonáhle klasifikácia začne v pohľade rozpoznávať trhy (measured > 0), automaticky sa vráti na viewBase.
    const provenJunk = !!(schedViews && v.completions > 0 && measured === 0 && !isHighYieldBulk);
    const effCadence = provenJunk ? junkCadence : views.cadence(v.view, isHighYieldBulk ? highYieldSec : viewBase);
    if (effCadence > 0) rawViewRps += 1 / effCadence;
    if (!views.due(v.view, now, isHighYieldBulk ? highYieldSec : viewBase)) continue;
    if (provenJunk && now - (v.refreshAt || 0) < junkCadence) continue;
    const junkProbeDue = !!(provenJunk && now - (v.refreshAt || 0) >= junkCadence);
    // poradie z REÁLNEHO pokrytia (coveredMatches/knownTargets) váženého zdieľaným multiplierom
    // a spôsobilosťou riadkov brány (nie surovým wanted); neznámy pohľad dostane ohraničenú rezervu.
    let demand = 0;
    const seen = new Set([...(v.coveredMatches || []), ...v.knownTargets.keys()]);
    for (const fid of seen) {
      const fixture = matches.get(fid);
      if (fixture?.absent || fixture?.srl || (Number.isFinite(fixture?.start) && fixture.start <= now)) continue;
      const r = rowOf(fid);
      if (schedRows && (!r || r.ek <= 0)) continue;
      const d = demandOf(fid);
      const w = d > 0 ? d : (r && r.ek > 0 ? 0.25 : 0);
      if (w > 0) demand += w * (Number.isFinite(fixture?.start) && fixture.start - now <= 3600 ? 1.5 : 1);
    }
    // Rezerva sa viaže len na DEKLAROVANÉ pohľady (nedeklarovaná diagnostická sonda je opt-in
    // a nesmie sa tlačiť pred merané pohľady); completion === 0 zahŕňa aj chybové dokončenia.
    const unprobed = v.completions === 0 && v.declaredSports.size > 0;
    const dataAge = Math.min(86400, Math.max(0, v.lastRowsAt ? now - v.lastRowsAt : now - (v.refreshAt || 0)));
    // So signálom brány skórujeme meraný výnos (vážený prekryvom/spôsobilosťou pokrytých zápasov);
    // pohľad s measured===0 nikdy neprebije meraný pohľad. Bez signálu brány ostáva neutrálny dopyt.
    const effDemand = schedViews ? (measured > 0 ? measured * (1 + Math.min(1, demand / 20)) : 0) : demand;
    const score = effDemand + dataAge / 86400;
    candidates.push({view: v.view, demand: effDemand, measured, v3cells, v3due, openCells: v.openCells, dataAge, cover: seen.size, score, unprobed,
      highYieldBulk: isHighYieldBulk, junkProbeDue, sportIds: [...v.declaredSports],
      zero: v.state === 'zero', declared: v.declaredSports, known: v.knownTargets});
  }
  // Presné pokrytie čakajúceho exact: pohľad musí mať pozorované VŠETKY žiadané oppId (ak sú zadané)
  // a žiadané eventId v TOM istom pohľade (knownTargets z reálnej odpovede). Čiastočné pokrytie (napr. dc
  // bez bunky '12') nesmie plytvať fetchom pohľadu – patrí rovno na detail.
  for (const c of candidates) {
    c.verify = [];
    for (const [fid, t] of verifyTargets) {
      const rec = c.known.get(String(fid));
      if (!rec) continue;
      const hasOpps = !!(t.opps && t.opps.size > 0);
      const hasEvents = !!(t.events && t.events.size > 0);
      if (!hasOpps && !hasEvents) continue;
      const oppsOk = !hasOpps || [...t.opps].every(o => rec.opps.has(String(o)));
      const eventsOk = !hasEvents || [...t.events].every(e => rec.events.has(String(e)));
      if (oppsOk && eventsOk) c.verify.push(String(fid));
    }
  }
  candidates.sort((a, b) =>
    (b.verify.length - a.verify.length) ||
    // ohraničená rezerva: nikdy nedokončený deklarovaný pohľad má prednosť pred preskúmanými
    // (pokým sa nenaučí jeho výnos); skúška je ohraničená tým, že prvý completion rezervu ruší.
    ((a.unprobed ? 0 : 1) - (b.unprobed ? 0 : 1)) ||
    ((b.measured > 0 ? 1 : 0) - (a.measured > 0 ? 1 : 0)) ||
    ((b.highYieldBulk ? 1 : 0) - (a.highYieldBulk ? 1 : 0)) ||
    (b.score - a.score) || (a.view < b.view ? -1 : 1));

  // 3. detaily: splatné podľa veku vlastného detailu voči efektívnemu cieľu (horizont × vrstva).
  // Pri známom efektívnom rozpočte (`budgetRps > 0`) držíme pracovnú množinu detailov ohraničenú
  // kapacitou `detailRps * detailCycleSec` (< 300 s TTL), aby ďaleké zápasy (>12 h / >48 h) nehromadili
  // desaťtisíce expirovaných detail-only trhov, ktoré udržateľné tempo nedokáže obnoviť. Všetky zápasy
  // naďalej ostávajú objavené a čerstvo obnovované hromadnými v2/v3 pohľadmi aj cieleným C4 verify.
  const neverShare = Math.min(0.8, Math.max(0, num(cfg.neverShare) ?? 0.25));
  const bgShare = Math.min(0.8, Math.max(0, num(cfg.backgroundShare) ?? 0.15));
  const farShare = Math.min(1, Math.max(0, num(cfg.farShare) ?? 0.10));
  const targets = Array.isArray(cfg.detailTargets) && cfg.detailTargets.length ? cfg.detailTargets : DEFAULT_DETAIL_TARGETS;
  const detailCycleSec = Math.max(60, Math.min(260, num(cfg.detailCycleSec) ?? 210));
  const wsRefreshSec = Math.min(200, Math.max(60, Math.floor(detailCycleSec * 0.9)));
  let wsPaceFloor = 0;
  let workingSet = null;
  let detailBudget = null;
  let detailRps = 0;
  let fast = null, rotationSec = 0, hotSec = 30;
  if (hasBudget) {
    const discRps = 1 / discSec;
    const cappedViewRps = Math.min(rawViewRps, budgetRps * 0.35);
    detailRps = Math.max(0.01, budgetRps - discRps - cappedViewRps);
    const wsCap = Math.max(1, Math.floor(detailRps * detailCycleSec));
    const pool = [];
    const pinned = new Set();
    for (const m of matches.all()) {
      if (m.srl || m.absent || m.inLive || (notFoundIds && notFoundIds.has(m.id))) continue;
      const start = num(m.start);
      const startIn = start !== null ? start - now : Infinity;
      if (start !== null && startIn <= 0) continue;
      const isHot = hot.has(m.id) || refreshPriority(snapUse, m.id) === 2;
      if (isHot) {
        hot.add(m.id);
        pinned.add(m.id);
        continue;
      }
      const verified = verifiedOf(m.id);
      const row = rowOf(m.id);
      const eligible = !schedRows || !!row;
      const hasDetail = Boolean(m.detailAt || gatewayRead(m.id));
      // Hladké posuvné okno podľa štartu s 30 min hysterézou pre už čítané detaily proti kmitaniu na hrane.
      const effStartIn = Number.isFinite(startIn) ? startIn - (hasDetail ? 1800 : 0) : Infinity;
      const singleTableOnly = m.countTables === 1 && !(row?.dd > 0) && !(row?.mk > 0);
      const rankGroup = verified ? 0 : (refreshPriority(snapUse, m.id) ? 1 : (eligible ? (singleTableOnly ? 3 : 2) : 4));
      const lead = hasDetail && row?.dd > 0 && !row.mk && startIn < URGENT_NEAR_SEC &&
        !(m.detailBackoffUntil > now) ? expiryLead(row) : null;
      // Výnos detailu je iba to, čo sme odvtedy nenašli aj v zozname. Po reštarte
      // alebo pri neúplnom detaile má nezávislý dlh z brány vždy prednosť pred nulou.
      const debt = num(nativeDue?.[m.id]?.[1]) ?? 0;
      const cells = schedRows && eligible && !(m.detailBackoffUntil > now)
        ? Math.max(debt, m.remainingDetail?.size ?? m.detailCells ?? 0) : 0;
      pool.push({id: m.id, rankGroup, effStartIn, countTables: m.countTables ?? 0, hasDetail, lead, m, cells, eligible, startIn});
    }
    pool.sort((a, b) =>
      (a.rankGroup - b.rankGroup) ||
      (a.effStartIn - b.effStartIn) ||
      (b.countTables - a.countTables) ||
      (a.id < b.id ? -1 : 1));
    const paired = pool.filter(j => j.rankGroup < 2);
    if (pinned.size / hotSec + paired.length / wsRefreshSec > detailRps) {
      // Nevyhladovať rotáciu ani pri návale aktívnych kandidátov. TTL sa tým nemení.
      hotSec = Math.max(hotSec, Math.ceil(pinned.size / (detailRps * (paired.length ? 0.5 : 1))));
      const available = detailRps - pinned.size / hotSec;
      paired.sort((a, b) => a.startIn - b.startIn);
      fast = new Set(paired.slice(0, Math.floor(available * wsRefreshSec * 0.4)).map(j => j.id));
      if (paired.length > fast.size) {
        rotationSec = Math.max(wsRefreshSec, Math.ceil((paired.length - fast.size) / (available - fast.size / wsRefreshSec)));
      }
    }
    workingSet = new Set(pinned);
    const remaining = Math.max(0, wsCap - workingSet.size);
    const size = pinned.size + Math.min(remaining, pool.length);
    wsPaceFloor = Math.min(wsRefreshSec, Math.floor((size / detailRps) * 0.85));
    // Jedno miesto na hrane pre zachrániteľný detail namiesto prvého čítania rovnakej priority.
    // Neber posledné prvé čítanie, hot/verified, manifest ani miesto skoršieho časového pásma.
    if (!fast && remaining > 1 && remaining < pool.length && schedRows) {
      const edge = pool[remaining - 1];
      const edgeRow = rowOf(edge.id);
      if (!edge.hasDetail && edge.rankGroup > 0 && edgeRow && !edgeRow.mk && !edgeRow.dd &&
          pool.some((j, i) => i < remaining - 1 && !j.hasDetail && !(j.m.detailBackoffUntil > now))) {
        let best = null;
        for (let i = remaining; i < pool.length; i++) {
          const j = pool[i];
          if (j.rankGroup !== edge.rankGroup) break;
          if (!(j.lead > 0 && j.lead <= URGENT_LEAD_SEC) || (best && j.lead >= best.lead)) continue;
          if (targetFor(j.startIn, targets) !== targetFor(edge.startIn, targets)) continue;
          if (j.m.detailAt && now - j.m.detailAt < interval(j.m, j.startIn)) continue;
          best = j;
        }
        if (best) pool[remaining - 1] = best;
      }
    }
    // Chráň najbližšie štarty a všetky vyššie priority, potom čo najviac otvorených
    // trhov na rovnaký náklad (1 detail). Pri zhode ponechaj pôvodné poradie.
    // Neber zachránený detail na hrane ani poslednú rezervu prvého čítania.
    // S rotáciou chvosta už netreba napevno obnovovať aj riedke detaily za hranicou hodiny.
    let keep = nativeDue ? Math.min(1, remaining) : Math.ceil(remaining / 5);
    while (keep < remaining && keep < pool.length && pool[keep].rankGroup < 2) keep++;
    if (!fast && schedRows && keep < remaining && remaining < pool.length) {
      for (let i = 0; i < keep; i++) workingSet.add(pool[i].id);
      const edge = pool[remaining - 1];
      if (edge.lead > 0 && edge.lead <= URGENT_LEAD_SEC) workingSet.add(edge.id);
      for (let i = 0; i < remaining && workingSet.size < size; i++) {
        if (pool[i].eligible && !pool[i].hasDetail && !(pool[i].m.detailBackoffUntil > now)) {
          workingSet.add(pool[i].id);
          break;
        }
      }
      // Ponechaj ochranu poslednej hodiny aj pri vlne riedkych štartov.
      const nearLimit = pinned.size + Math.floor(remaining * 0.8);
      const byYield = [];
      for (let i = keep; i < pool.length; i++) {
        const j = pool[i];
        if (j.cells <= 0) continue;
        if (j.startIn < 3600 && workingSet.size < nearLimit) workingSet.add(j.id);
        else byYield.push(j);
      }
      byYield.sort((a, b) => b.cells - a.cells);
      for (const j of byYield) {
        if (workingSet.size >= size) break;
        workingSet.add(j.id);
      }
    }
    for (let i = 0; workingSet.size < size; i++) workingSet.add(pool[i].id);
    detailBudget = {
      rps: +detailRps.toFixed(3),
      cap: wsCap,
      working_set: workingSet.size,
      overlap: pinned.size + paired.length, hot_sec: hotSec, rotation_sec: rotationSec, overdue: 0, solo_due: 0,
      deferred: Math.max(0, pool.length - Math.min(pool.length, remaining)),
    };
  }

  function interval(m, startIn, tier = tierOf(m.id), isHot = hot.has(m.id),
                    row = rowOf(m.id), verified = verifiedOf(m.id), far = isFar(startIn)) {
    const baseTarget = startIn >= 0 && startIn !== Infinity ? targetFor(startIn, targets) : FAR_TARGET_SEC;
    let eff = baseTarget * multi(m.id);   // zdieľaný kanonický multiplier skracuje cieľ (verified-only)
    if (isHot) eff = Math.min(eff, 30);
    // Pri splatnom detail-only trhu:
    // - blízke (<12 h), overené alebo hot/prekryté: 180 s (TTL 300 s mínus plánovací predstih 120 s)
    // - stredné (12–48 h): 300 s (obnovuj pri voľnej kapacite bez zahltenia <12 h)
    // - vzdialené (>48 h, neoverené, ne-hot): nedegraduj na 180 s (min 900 s), chvost nesmie topiť frontu.
    if (row?.dd > 0) {
      if (verified || isHot || tier !== 'unmatched' || (Number.isFinite(startIn) && startIn <= URGENT_NEAR_SEC)) {
        eff = Math.min(eff, 180);
      } else if (!far) {
        eff = Math.min(eff, 300);
      } else {
        eff = Math.min(eff, 900);
      }
    }
    // Cieľ kadencie, nie garancia TTL: verify, výpadok či 429 uberajú zo spoločného rozpočtu.
    if (workingSet !== null) {
      eff = Math.min(eff, wsRefreshSec);
      if (!isHot && !verified && (detailBudget?.deferred > 0 || !(Number.isFinite(startIn) && startIn < 3600))) {
        eff = Math.max(eff, wsPaceFloor);
      }
    }
    return Math.max(15, eff);
  }
  function isFar(startIn) {
    return startIn === Infinity || startIn > (targets.at(-1) || [48, 1800])[0] * 3600;
  }

  const due = [];
  let repair = null, sweep = null, deferredDue = 0;
  for (const m of matches.all()) {
    if (m.srl || m.absent || m.inLive || (notFoundIds && notFoundIds.has(m.id))) continue;
    const start = num(m.start);
    const startIn = start !== null ? start - now : Infinity;
    if (start !== null && startIn <= 0) continue;
    const priority = hot.has(m.id) ? 3 : fast?.has(m.id) ? 2 : refreshPriority(snapUse, m.id) ? 1 : 0;
    if (fast) {
      const age = m.detailAt ? now - m.detailAt : Infinity;
      const goal = priority === 3 ? hotSec : priority === 2 ? wsRefreshSec : priority ? rotationSec : FAR_TARGET_SEC;
      if (age < goal) continue;
      if (priority) detailBudget.overdue++;
      else detailBudget.solo_due++;
    }
    if ((m.detailBackoffUntil || 0) > now) continue;
    if (!fast && workingSet !== null && !workingSet.has(m.id)) {
      if (!nativeDue || startIn <= 0) continue;
      const age = m.detailAt ? now - m.detailAt : Infinity;
      if (age < wsRefreshSec) continue;
      const row = rowOf(m.id);
      const lead = expiryLead(row);
      // Aj mimo množiny zachráň blízku detail-only expiráciu. Patrí do normálneho
      // EDF poradia, nie do súťaže s dávno expirovaným dlhom. Neopakuj čerstvý detail.
      if (!(startIn < 3600 && row?.dd > 0 && lead !== null && lead >= 0 && lead <= URGENT_LEAD_SEC)) {
        const stale = nativeDue[m.id];
        const debt = Array.isArray(stale) && Number.isFinite(stale[0]) && num(stale[1]) > 0;
        const overdue = age >= (start === null ? 1800 : targetFor(startIn));
        if (!debt && !overdue) continue;
        deferredDue++;
        // Dlžné výbery a FIFO prvých/zmeškaných čítaní majú rozdielne jednotky.
        // Ani veľmi stará hlavička s čerstvým bulk nesmie prebiť opravu v jej slote.
        const weight = debt ? Math.min(planEpoch - stale[0], age) * Math.sqrt(Math.sqrt(stale[1]))
          : (m.detailAt ? age : now - m.firstSeen + wsRefreshSec);
        if (weight > ((debt ? repair : sweep)?.weight ?? -Infinity)) {
          const job = {id: m.id, sweep: !debt, nativeRepair: debt, weight, cls: 0,
            tier: tierOf(m.id), never: !m.detailAt && !gatewayRead(m.id), far: isFar(startIn), startIn};
          if (debt) repair = job;
          else sweep = job;
        }
        continue;
      }
    }
    const tier = tierOf(m.id);
    const isHot = hot.has(m.id);
    const row = rowOf(m.id);
    const verified = verifiedOf(m.id);
    const far = isFar(startIn);
    const eff = interval(m, startIn, tier, isHot, row, verified, far);
    const age = m.detailAt ? now - m.detailAt : Infinity;
    if (!fast && age < eff) continue;
    if (!fast && detailBudget) {
      if (priority) detailBudget.overdue++;
      else detailBudget.solo_due++;
    }
    // Nikdy nečítaný detail je zálohový dopĺňač (hlavné trhy už potvrdzujú pohľady): počíta sa ako
    // dvojnásobne zmeškaný, nie nekonečne – inak po každom novom zbere ~100 min vytláča blízke zápasy.
    // Pokrok dopĺňania drží neverShare v pickDetail.
    const score = priorityScore(snapUse, m.id, {ageSec: m.detailAt ? Math.min(age, 1e7) : 2 * eff, targetSec: eff, startInSec: startIn})
      * (wanted.has(m.id) ? 1.5 : 1) * (isHot ? 2 : 1);
    // Prioritné poradie z MERANEJ splnenosti brány (žiadna heuristika podobnosti):
    //   trieda 3: overený zápas s použiteľnými kľúčmi (verified_* provenance, nikdy hint)
    //   trieda 2: overený zápas bez použiteľných kľúčov
    //   trieda 1: len detailom obnoviteľné kľúče blízko expirácie / za ňou, ALEBO dôkazne chýbajúca
    //     zaznamenaná štruktúra (mk>0 z manifestu brány – záznamy, ktoré žiadna odpoveď tohto procesu
    //     detailne nepotvrdila; bez detailu sa v signáli nikdy neobjavia)
    //   trieda 0: pozadie – objavovanie štruktúry, zápasy bez dôkazu použiteľnosti a zápasy, ktorých
    //     splatné kľúče sú výlučne bulk-obnoviteľné (obnovujú ich pohľady za zlomok ceny jedného detailu)
    // Bez signálu brány žiadna fikcia: všetko je trieda 0 a poradie drží doterajší skóre.
    const needDetail = !!row && (row.dd > 0 || row.mk > 0);
    const cls = !row ? 0 : (verified && row.ek > 0 ? 3 : verified ? 2 : needDetail ? 1 : 0);
    // Chýbajúca zaznamenaná štruktúra (mk>0) je splatná vždy: ak už má zápas splatný kľúč, drží sa jeho
    // leadu od expirácie; inak je naliehavejšia než čokoľvek so známou expiráciou – v signáli neexistuje.
    const lead = row && row.mk > 0 ? (expiryLead(row) === null ? -Infinity : Math.min(expiryLead(row), 0)) : expiryLead(row);
    // Opakovaný detail zápasu, ktorého splatné kľúče sú už všetky bulk-obnoviteľné (pohľady ich držia
    // čerstvé za zlomok ceny), je takmer mŕtva práca: ponecháva sa len pre štruktúru (wanted) a slabne.
    const viewCovered = !!(row && row.dk > 0 && row.dd === 0 && !(row.mk > 0));
    const ordScore = viewCovered && !wanted.has(m.id) ? score * 0.25 : score;
    due.push({id: m.id, priority, age, score: ordScore, baseScore: score, cls, lead, viewCovered,
      nativeDebt: !!nativeDue?.[m.id],
      admittedAge: detailBudget?.deferred && m.detailCells && m.detailAt && row && !viewCovered ? age : 0,
      dd: row ? row.dd : 0, eligible: !schedRows || !!row,
      countTables: m.countTables ?? 0, firstSeen: m.firstSeen,
      ek: row ? row.ek : null, mk: row ? row.mk : 0, tier, never: !m.detailAt && !gatewayRead(m.id), startIn, start: start ?? Infinity,
      far});
  }
  // wanted zápasy, ktoré katalóg (zatiaľ) nepozná – dostanú rovnakú šancu ako neprečítané; dôkaz manifestu
  // z riadku sa nestráca (zápas mimo katalógu stále môže mať zaznamenanú štruktúru z minulého behu).
  for (const id of wanted) {
    if (matches.get(id) || verifyFixtureIds.has(id) || verifyTargets.has(String(id)) || (notFoundIds && notFoundIds.has(id))) continue;
    if (workingSet !== null && !workingSet.has(id)) {
      if (!hot.has(id) && !refreshPriority(snapUse, id) && workingSet.size >= detailBudget.cap) {
        detailBudget.deferred++;
        continue;
      }
      workingSet.add(id);
      detailBudget.working_set = workingSet.size;
    }
    const urow = rowOf(id);
    const umk = urow ? urow.mk : 0;
    due.push({id, priority: hot.has(id) ? 3 : refreshPriority(snapUse, id), age: Infinity,
      score: 3, baseScore: 3, cls: umk > 0 ? 1 : 0, lead: umk > 0 ? -Infinity : null, viewCovered: false,
      dd: urow ? urow.dd : 0, eligible: !schedRows || !!urow,
      ek: null, mk: umk, tier: 'unmatched', never: !gatewayRead(id), startIn: Infinity, start: Infinity, far: false, unknown: true});
  }
  // Poradie: najprv trieda; v rámci cls>=1 horizont štartu (<3 h, 3–12 h, 12–48 h, >48 h) a
  // zachrániteľné čerstvé (0 < lead <= 120) PRED už expirovanými (lead <= 0), čím sa preruší EDF
  // špirála najstaršie-expirovaný-prvý (kde 40 h chvost vytláčal blízke zápasy tesne pred expiráciou).
  // Detaily mimo signálu (cls===0) držia len skóre – správanie bez brány ostáva neutrálne.
  due.sort((a, b) =>
    (b.priority - a.priority) ||
    (fast && a.priority && (b.age - a.age || a.startIn - b.startIn)) ||
    (b.cls - a.cls) ||
    (a.cls >= 1 ? compareActiveDetail(a, b) : ((a.lead === null ? Infinity : a.lead) - (b.lead === null ? Infinity : b.lead))) ||
    (b.score - a.score) || (a.start - b.start) || (a.id < b.id ? -1 : 1));

  for (const job of [repair, sweep]) if (job) {
    job.saturated = deferredDue > detailBudget.cap;
    due.push(job);
  }
  return {discoverJob, viewJobs: candidates, detailJobs: due, detailBudget,
    verifyFixtureIds, shares: {neverShare, bgShare, farShare}, tierOf, hot, wanted, snapshot: snap};
}

const SOON_SEC = 3 * 3600;
const URGENT_NEAR_SEC = 12 * 3600;
const URGENT_LEAD_SEC = 60;
const horizonBand = j => {
  if (!Number.isFinite(j.startIn)) return 3;
  if (j.startIn < SOON_SEC) return 0;
  if (j.startIn < URGENT_NEAR_SEC) return 1;
  if (!j.far) return 2;
  return 3;
};
const salvageRank = j => {
  const l = j.lead;
  if (l === null || l === undefined) return 3;
  if (l > 0) return 0;           // zachrániteľné čerstvé pred expiráciou (najmenší kladný lead skôr)
  if (l === -Infinity) return 1; // manifest medzera (mk>0) / nikdy nepotvrdený kľúč
  return 2;                      // už expirované (<= 0): najskôr začínajúce / najnovšie expirované
};
const compareActiveDetail = (a, b) => {
  const hb = horizonBand(a) - horizonBand(b);
  if (hb) return hb;
  const sr = salvageRank(a) - salvageRank(b);
  if (sr) return sr;
  const r = salvageRank(a);
  if (r === 0) return a.lead - b.lead;
  if (r === 2) return ((a.start ?? Infinity) - (b.start ?? Infinity)) || ((b.score ?? 0) - (a.score ?? 0)) || (b.lead - a.lead);
  return 0;
};
const isUrgentDetail = j => (j.cls >= 2) || (
  j.cls === 1 &&
  (j.dd === undefined ? !(j.mk > 0) : j.dd > 0) &&
  j.lead !== null && j.lead !== undefined && j.lead <= URGENT_LEAD_SEC &&
  Number.isFinite(j.startIn) && j.startIn < URGENT_NEAR_SEC
);
const neverBucket = j => (Number.isFinite(j.startIn) && j.startIn >= 0) ? targetFor(j.startIn) : FAR_TARGET_SEC;
const betterNever = (a, b) => {
  const ea = a.eligible !== false ? 1 : 0, eb = b.eligible !== false ? 1 : 0;
  if (ea !== eb) return ea > eb;
  const ba = neverBucket(a), bb = neverBucket(b);
  if (ba !== bb) return ba < bb;
  const ta = a.countTables ?? 0, tb = b.countTables ?? 0;
  if (ta !== tb) return ta > tb;
  const sa = Number.isFinite(a.startIn) ? a.startIn : Infinity;
  const sb = Number.isFinite(b.startIn) ? b.startIn : Infinity;
  return sa < sb;
};

// Poradie v detailnom lane s rezervami: z posledných `window` volieb musí byť aspoň podiel
// never-read a aspoň podiel nespárovaných (unmatched), inak sa zvolí najlepší kandidát tej skupiny.
// Far lane má strop podielu – pri preplnení čaká na voľnú kapacitu. Rezervy nikdy nesmú vyhladovať
// overený prekryv (cls >= 2) ani blízke (<12 h) expirujúce detail-only zápasy (cls === 1, lead <= 60).
export function pickDetail(detailJobs, history, {neverShare, bgShare, farShare}, window = 20) {
  if (!detailJobs.length) return null;
  if (detailJobs[0].priority) return detailJobs[0];
  const recent = history.slice(-window);
  const ratio = pred => recent.length ? recent.filter(pred).length / recent.length : 0;
  const isNever = j => j.never, isBackground = j => j.tier === 'unmatched' && !j.cls, isFar = j => j.far;
  const sweep = detailJobs.at(-1).sweep ? detailJobs.at(-1) : null;
  const last = detailJobs.at(sweep ? -2 : -1);
  const repair = last?.nativeRepair ? last : null;
  const tail = j => j.nativeRepair || j.sweep;
  let deferred = repair || sweep;
  if (deferred) {
    if (sweep && repair) {
      const previous = recent.filter(tail).slice(-3);
      if (previous.length === 3 && previous.every(j => j.nativeRepair)) deferred = sweep;
    }
    detailJobs = detailJobs.slice(0, repair && sweep ? -2 : -1);
    if (!detailJobs.length) return deferred;
  }
  const near = detailJobs.filter(j => !j.far);
  const far = detailJobs.filter(j => j.far);
  // Overený prekryv (cls >= 2) má absolútnu prednosť pred rezervami (never/bg/far).
  if (detailJobs[0].cls >= 2) return near[0]?.cls >= 2 ? near[0] : detailJobs[0];
  const head = near[0] || far[0];
  let urgent = null;
  for (const j of near) {
    if (!isUrgentDetail(j)) continue;
    if (!urgent || compareActiveDetail(j, urgent) < 0) urgent = j;
  }
  if (urgent?.never) return urgent;
  // Jedna spoločná rezerva pre oba druhy dlhu. Pri preťažení 1 zo 4 namiesto 1 z 5,
  // nikdy na úkor overeného prekryvu ani zachrániteľnej blízkej expirácie.
  if (deferred && (!urgent || (deferred.saturated && urgent.lead < 0))
      && !recent.slice(deferred.saturated ? -3 : -4).some(tail)) {
    // Ak je dlh už prijatý, nepredbiehaj ho prvým čítaním s čerstvým bulk.
    if (!repair && !recent.some(j => j.nativeDebt)) {
      const admitted = detailJobs.find(j => j.nativeDebt);
      if (admitted) return admitted;
    }
    return deferred;
  }
  // Pri veľkom rade známych neprečítaných zápasov dočasne presuň časť opakovaní na prvé čítanie,
  // ale stropuj na 0,50 (nie 0,80) a iba pri absencii naliehavej expirácie – 0 overeného prekryvu
  // tak nikdy nezabije čerstvosť detail-only trhov.
  if (!urgent && neverShare > 0 && detailJobs.length >= window && detailJobs[0].cls < 2) {
    let unread = 0;
    for (const j of detailJobs) if (j.never && j.countTables > 0 && j.eligible !== false && !j.far) unread++;
    if (unread >= window) neverShare = Math.max(neverShare, Math.min(0.5, unread / detailJobs.length));
  }
  // Blízke expirujúce detail-only zápasy (cls===1, dd>0, lead<=60, <12h) nesmie vytlačiť bgShare,
  // farShare ani rozšírené neverShare; pri prázdnej histórii / nespôsobilých / vzdialených vyhráva urgent,
  // pri plnej histórii nechá najviac základný ohraničený podiel (<=0,25) len pre spôsobilé blízke prvé čítania.
  const effNeverShare = urgent ? (recent.length >= window ? Math.min(neverShare, 0.25) : 0) : neverShare;
  const rawNever = urgent ? detailJobs.filter(j => j.never && j.eligible !== false && !j.far) : detailJobs.filter(isNever);
  // Blízke (!far) prvé čítania majú vždy prednosť pred vzdialeným (>48 h) chvostom – aj keď má far mk>0.
  const nearNever = rawNever.filter(j => !j.far);
  const neverPool = nearNever.length ? nearNever : rawNever;
  if (neverPool.length && ratio(isNever) < effNeverShare) {
    let best = neverPool[0];
    if (best?.cls) return best; // overená identita, splatný detail alebo manifest pred odhadom výnosu
    // Jedno FIFO čítanie po štyroch prvých čítaniach chráni úzke aj neznáme ponuky (spôsobilé skôr).
    const fifo = recent.filter(isNever).length >= 4 && !recent.some(x => x.fifo);
    for (const j of neverPool) {
      if (fifo) {
        const ej = j.eligible !== false ? 1 : 0, eb = best.eligible !== false ? 1 : 0;
        if (ej !== eb ? ej > eb : (j.firstSeen ?? Infinity) < (best.firstSeen ?? Infinity)) best = j;
      } else if (betterNever(j, best)) {
        best = j;
      }
    }
    if (fifo) best.fifo = true;
    return best;
  }
  if (urgent) return urgent;
  // Po prijatí do obmedzenej množiny obslúž aj jej vzdialené detaily.
  // Druhé triedenie podľa horizontu by ich pri trvalej záťaži vyhladovalo.
  let oldest = null, maxDebt = 0;
  for (const j of detailJobs) {
    if (!j.admittedAge) continue;
    // Pri rovnakom dlhu uprednostni poslednú hodinu. Náskok je ohraničený
    // predstihom záchrany, aby čakanie vzdialeného detailu vždy prevážilo.
    const debt = j.admittedAge + (j.startIn < 3600 ? URGENT_LEAD_SEC : 0);
    if (debt > maxDebt) { oldest = j; maxDebt = debt; }
  }
  if (oldest && !head.never && !(head.mk > 0)) return oldest;
  if (ratio(isBackground) < bgShare) {
    const j = detailJobs.find(isBackground);
    if (j) return j;
  }
  // Vzdialené (>48 h) dostanú rezervný podiel len keď nehoria blízke splatné (<12 h, cls >= 1);
  // keď ostali len vzdialené, kapacita by inak ležala.
  const hasNearDueCls = near.some(j => j.cls >= 1 && horizonBand(j) <= 1);
  if (near.length && far.length && !hasNearDueCls && ratio(isFar) < farShare) return far[0];
  return head || null;
}

// Férovosť lane-ov: verify (C4) má absolútnu prednosť pred férovostnými rezervami.
// Discovery a detail (backfill) si držia podiel pri záplave pohľadov; pohľad bez meranej hodnoty /
// overenia / prvej sondy nikdy nepredbehne detail.
export function pickLane(avail, history, {discoveryShare = 0.2, backfillShare = 0.50, window = 12} = {}) {
  if (avail.verify) return 'verify';
  const viewHigh = typeof avail.viewPriority === 'boolean'
    ? avail.viewPriority
    : (avail.view && typeof avail.view === 'object'
        ? Boolean((avail.view.verify && avail.view.verify.length > 0) || avail.view.unprobed || (avail.view.v3due > 0) || (avail.view.measured >= 5) || avail.view.highYieldBulk)
        : Boolean(avail.view));
  const recent = history.slice(-window);
  if (recent.length >= window) {
    const frac = lane => recent.filter(x => x === lane).length / recent.length;
    if (avail.discovery && frac('discovery') < discoveryShare) return 'discovery';
    if (avail.detail && frac('detail') < backfillShare) return 'detail';
  }
  if (avail.discovery) return 'discovery';
  if (avail.view && viewHigh) return 'view';
  if (avail.detail) return 'detail';
  if (avail.view) return 'view';
  return null;
}

// Registrácia pozorovania zoznamu do katalógu; vráti štatistiku pre telemetriu.
// complete: či pass skončil s nextPage=false. Neúplný pass NIKDY neodstráni zápasy.
// resetAbsent: true pre autoritatívny zoznam v2/offer; false pre čiastkový pohľad v3/offer.
export function ingestList(scan, now, matches, views, catalogue, {complete, resetAbsent = true}) {
  const stats = {sports: 0, matchesNew: 0, matches: 0, srl: 0, viewsDeclared: 0};
  const declaredByView = new Map();
  for (const [sid, s] of scan.sports) {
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
    // Len pre plánovanie: zhodný zápas + eventId + oppId v novšej ponuke.
    // Neprenášame čas ani neodvodzujeme odstránenie z neúplného pohľadu.
    if (existed?.remainingDetail?.size && now > existed.detailAt) {
      for (const c of m.cells) {
        if (c.open && existed.remainingDetail.get(c.oppId) === c.eventId) existed.remainingDetail.delete(c.oppId);
      }
    }
    const keepAbsent = !resetAbsent && existed?.absent === true;
    matches.observe(m.id, {
      sportId: m.sportId, sportName: m.sportName, competition: m.competition,
      competitionId: num(m.match.competitionId), competitionAnnualId: num(m.match.competitionAnnualId),
      name: typeof m.match.nameFull === 'string' ? m.match.nameFull : null,
      home: typeof m.match.participantHome === 'string' ? m.match.participantHome : null,
      away: typeof m.match.participantVisiting === 'string' ? m.match.participantVisiting : null,
      start, inLive: m.live, url: typeof m.match.url === 'string' ? m.match.url : null,
      countTables: num(m.match.countEventTables), listAt: now, srl, absent: keepAbsent,
    }, now);
    stats.matches++;
  }
  return {scan, stats, seenIds, complete};
}

// Pozorovanie detailu: aktualizuje vek a štruktúru zápasu v katalógu.
export function ingestDetail(scan, now, matches, detailCells) {
  if (!scan?.completeTables || scan.id === null || matches.get(scan.id)?.detailAt > now) return null;
  const remainingDetail = new Map();
  for (const c of scan.cells) if (c.open) remainingDetail.set(c.oppId, c.eventId);
  matches.observe(scan.id, {
    detailCells, remainingDetail,
    detailAt: now, countTables: scan.tables || undefined, superSportId: scan.superSportId ?? undefined,
    competitionId: scan.competitionId ?? undefined,
    name: scan.name, url: scan.url, start: scan.start, inLive: scan.live,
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
