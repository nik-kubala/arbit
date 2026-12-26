// Samostatný zberač Stake (prematch) – verejná ponuka stake.com, NEPRIHLÁSENÁ karta v okne automatu.
// Stránka má GraphQL (POST /_api/v1/graphql); každú požiadavku vykoná otvorená karta stake.com (fetch v jej kontexte),
// plánuje ich tento program. Wave 2B redizajn (5. 12. 2026) podľa surebet docs/Stake/RESEARCH.md a SHARED_CONTRACTS:
//   1. dynamické objavovanie športov: dokázaný inventár 7 bežných + esport slugy cez sportList(sportType:esport)
//      (jediný tvar doložený v Mirovom zberači aj v archíve scrapery-porovnavac – žiadne vymyslené sondy);
//      turnaje športu sa čítajú stránkovane `tournamentList(limit, offset)` presne po Mirových stranách,
//   2. plná natívna akvizícia: dotaz BEZ filtra skupín (archív scrapery-porovnavac dokladuje, že takto prídu všetky
//      skupiny) so statusmi [active, suspended, deactivated]; natívne id/slug/status/špecifikátory/extId sa nestracajú,
//   3. jeden rozpočet: všetky požiadavky (objavovanie, prechody turnajov, verify) cez jeden AdaptiveRate; worker pool
//      len prekrýva RTT, nikdy nenásobí tempo; HTTP stránky v produkcii čaká na ten istý permit pred odoslaním,
//   4. po objavení zdrojov využíva pozadie len kapacitu, ktorá zostane po splatných prekryvoch;
//      objavovanie je naopak ohraničené dávkami (1 šport + pauza úmerná trvaniu), takže nikdy nevyhladoví ceny
//   5. verify: cielený dotaz slugFixture(fixture:) – tvar dokladuje Mirov compare.js – striktne len pre známy zápas
//      z katalógu; Gateway rieši fresh_enough pred dispatchom, takže každý lístok robí čerstvý detail a čaká na
//      prijatie bránou (waitForReceipt); výsledok je vždy aditívny detail (bez autority odstránenia peerov),
//      presné natívne ID nesie upload, nie textové porovnanie cien,
//   6. SRL/simulované turnaje sa filtrujú pri objavovaní (výnimka z collect-all podľa C1) s počítadlom,
//   7. žiadne obchádzanie: 401/403/407/429/challenge = STOP (zber stojí), žiadne opakovanie ani druhá cesta.
// Zásady: len čítanie ponuky, žiadne prihlásenie. Odmietnutie preberá trvalý zákaz brány.
// Bez siete a bez Chrome sa dá testovať (všetko okolie prichádza cez `d`).
import {siteOff, looksHtml, gatewayPlan, createVerifyPoller} from './plan.mjs';
import {coopAttempt} from './browser-budget.mjs';
import {AdaptiveRate, restrictedStatus, retryAfter, statusOf} from './adaptive-rate.mjs';
import {createWorkerPool} from './pool.mjs';
import {overlapFactor, overlapSnapshot, overlapTier, refreshPriority} from './overlap.mjs';
import {loadBookmakerConfig} from './bookmaker-config.mjs';

export const STAKE_ORIGIN = 'https://stake.com';
export const STAKE_HOME = STAKE_ORIGIN + '/sports/home';
// Dokázaný inventár bežných športových slugov (Mirov zberač `M/src/providers/browser/stake.js` SPORTS,
// esporty sú samostatný slug na hru a objavujú sa sondou). Inventár nie je dôkaz úplnosti – preto
// dopĺňa sonda a každý objavený slug sa číta; vypnutie športu je výlučne operátorský filter `stake_sports`.
export const KNOWN_SPORTS = ['soccer', 'tennis', 'ice-hockey', 'basketball', 'table-tennis', 'volleyball', 'handball'];
const SLUG = /^[a-z0-9-]{1,120}$/;
// SRL / simulovaná realita: schválená výnimka z collect-all (C1) – filtruje sa pri objavovaní, nezberá sa vôbec.
const SRL_RE = /(?:\bsrl\b|simulated)/i;
// Platnosť kurzu: legacy STAKE_MAX_AGE_SEC=120; unified režim = 300 s (C2). Most zostaršené vyhodí sám.
export const PRE_MAX_AGE = 120;
export const UNIFIED_MAX_AGE = 300;
const HORIZON_GOALS = {lt_1h: 30, h1_6: 60, h6_24: 120, gt_24h: 180, unmatched_bg: 240};
export const PAGE = 50;             // fixtureList(limit: 50) – strop API (Miro: viac = error numberLessEqual)
export const MAX_PAGES = 20;        // technický strop strán jedného prechodu
export const DISC_LIMIT = 300;      // tournamentList(limit) – doložený strop turnajov na stránku (Miro/A: TOUR_PAGE)
export const MAX_DISC_PAGES = 5;    // doložené: posun turnajov športu končí po piatich stranách (Miro/A)
const MAX_WORKERS = 8;              // horný technický strop paralelných workerov (len prekrytie RTT)
const DISCOVERY_SEC = 300;          // katalóg športov/turnajov sa obnovuje najneskôr takto
const RETRY_SEC = 5;                // neúspešný prechod sa neopakuje skôr
const FXINDEX_KEEP = 20000;         // strop katalógu zápas -> turnaj (chráni pamäť)
const GOAL_CACHE_SEC = 10;          // medzi prepočtami cieľov turnaja (overlap sa mení zvolna)

// --- GraphQL dotazy (len polia doložené v Mirových súboroch alebo doterajšom produkčnom behu) ---
// Sonda esportov: `sportList(type:active, sportType:esport, limit:60)` je jediný tvar doložený v Mirovom
// zberači aj v archíve; žiadna širšia sonda bez `sportType` sa neskladá.
export const Q_ESPORTS = `query E{ sportList(type: active, sportType: esport, limit: 60){ slug } }`;
// Objavovanie turnajov športu: doložený tvar Mirovho zberača aj archívu – `slugSport.tournamentList` s
// kategóriou inline, stránkovaný `offset` (TOUR_PAGE = 300, päť strán). Žiadny vymyslený `categoryList`.
export const Q_DISCOVER = `query D($sport:String!,$offset:Int!){ slugSport(sport:$sport){ tournamentList(type: active, limit: 300, offset: $offset){ id slug name category{ slug name } fixtureCount(type: active) } } }`;
// Plný prechod turnaja: BEZ filtra skupín (archív: všetky skupiny) a so statusmi active/suspended/deactivated (M).
// templates(limit:150)/markets(limit:40) sú Mirove horné odhady; bez nich je serverový default nedoložený.
const FXFIELDS = `id slug name status provider extId data{ __typename ... on SportFixtureDataMatch { startTime isOutright teams{ name qualifier } competitors{ name } } }
  group: groups(status: [active, suspended, deactivated]){ name templates(limit: 150, includeEmpty: false){ extId name markets(limit: 40){ extId status specifiers outcomes{ extId name odds active } } } }`;
export const Q_FULL = `query T($sport:String!,$category:String!,$tournament:String!){ slugTournament(sport:$sport,category:$category,tournament:$tournament){ fixtureList(type: active, limit: 50){ ${FXFIELDS} } } }`;
export const Q_FULL_P = `query T($sport:String!,$category:String!,$tournament:String!,$offset:Int!){ slugTournament(sport:$sport,category:$category,tournament:$tournament){ fixtureList(type: active, limit: 50, offset: $offset){ ${FXFIELDS} } } }`;
// Cielená revalidácia jedného zápasu (Mirov compare.js:131-157) rozšírená o natívnu identitu (id, extId, statusy).
export const Q_DETAIL = `query V($f:String!){ slugFixture(fixture:$f){ ${FXFIELDS} } }`;
const DENIAL_CODES = {UNAUTHENTICATED: 401, FORBIDDEN: 403, RATE_LIMITED: 429, TOO_MANY_REQUESTS: 429};

// Výraz pre stránku: jedna požiadavka POST na vlastný GraphQL endpoint (rovnaký tvar ako doteraz).
export const fetchExpression = (query, variables) => `(async () => { try {
  if (!/(^|\\.)stake\\.com$/.test(location.hostname)) return JSON.stringify({s: -2, h: location.hostname});
  const r = await fetch('/_api/v1/graphql', {method: 'POST', credentials: 'include', redirect: 'manual', signal: AbortSignal.timeout(20000),
    headers: {'Content-Type': 'application/json', 'Accept': 'application/json'}, body: ${JSON.stringify(JSON.stringify({query, variables}))}});
  if (r.type === 'opaqueredirect') return JSON.stringify({s: 'redirect'});
  if (r.headers.get('cf-mitigated') === 'challenge') return JSON.stringify({s: 'challenge', retry: r.headers.get('Retry-After')});
  if (!r.ok) return JSON.stringify({s: r.status, retry: r.headers.get('Retry-After')});
  const t = await r.text();
  if (t.length > 6e6) return JSON.stringify({s: -3});
  const retry = r.headers.get('Retry-After');
  return retry ? JSON.stringify({s: 200, t, retry}) : '+' + t;
} catch (e) { return JSON.stringify({s: 0, e: String(e && e.name || e).slice(0, 40)}); } })()`;

// Orezanie natívneho zápasu na polia, ktoré brána potrebuje – identita, účastníci, stav a celá trhová
// štruktúra so všetkými natívnymi ID. Neznáme polia sa nekopíruju (žiadny bloat), ale nič z dokázanej
// identity sa nezahodí: trh je inštancia (extId) v šablóne (extId) so špecifikátormi, výber má extId.
const trimTeams = ts => Array.isArray(ts) ? ts.map(t => ({name: t && t.name, qualifier: t && t.qualifier})) : null;
export function trimFixture(f, {requestAt} = {}) {
  if (!f || typeof f !== 'object') {
    return {id: null, slug: null, name: null, status: null, provider: null, extId: null,
      data: {__typename: null, startTime: null, isOutright: null, teams: null, competitors: null}, group: []};
  }
  const d = f.data && typeof f.data === 'object' ? f.data : {};
  return {
    id: f.id ?? null, slug: f.slug ?? null, name: f.name ?? null, status: f.status ?? null,
    provider: f.provider ?? null, extId: f.extId ?? null,
    data: {
      __typename: d.__typename ?? null, startTime: d.startTime ?? null, isOutright: d.isOutright ?? null,
      teams: trimTeams(d.teams), competitors: Array.isArray(d.competitors) ? d.competitors.map(c => ({name: c && c.name})) : null,
    },
    // null = neúplná vetva, [] = potvrdená prázdna vetva. Súrodenci môžu niesť pozastavenie.
    group: !Array.isArray(f.group) ? null : f.group.map(g => ({
      name: (g && g.name) ?? null,
      templates: !Array.isArray(g?.templates) ? null : g.templates.map(t => ({
        extId: (t && t.extId) ?? null, name: (t && t.name) ?? null,
        markets: !Array.isArray(t?.markets) ? null : t.markets.map(m => !m || typeof m !== 'object' || Array.isArray(m) ? null : ({
          extId: m.extId ?? null, status: m.status ?? null, specifiers: m.specifiers ?? null,
          outcomes: (Array.isArray(m.outcomes) ? m.outcomes : []).map(o => ({
            extId: (o && o.extId) ?? null, name: (o && o.name) ?? null, odds: (o && o.odds) ?? null, active: (o && o.active) ?? null,
            ...(Number.isFinite(requestAt) && requestAt > 0 && o?.active === true && o.extId != null
              && Number.isFinite(o.odds) && o.odds > 1 ? {coop_observed_at: requestAt} : {}),
          })),
        })),
      })),
    })),
  };
}

// Riadok je použiteľný s neprázdnym natívnym id (číslo alebo opaque text vrátane UUID/desatinného – Python
// ho zachová ako reťazec) a platným slugom; `data.__typename` musí byť prítomný. Outright sa NEZAHADZUJE
// (Python ho drží v raw, len ho nezaradí do párovania). Zahadzuje sa len SRL/simulované a neznámy riadok.
export function validRow(f) {
  if (!f || !SLUG.test(String(f.slug || ''))) return false;
  const id = f.id;
  const okId = (typeof id === 'string' && id.trim() !== '' && !id.includes('|'))
    || (typeof id === 'number' && Number.isFinite(id) && id > 0);
  if (!okId) return false;
  const d = f.data;
  if (!d || typeof d !== 'object' || !d.__typename) return false;
  return true;
}

const isoMs = v => Date.parse(v);
// Fast layer (C5 `fast_layer / overlap_high`): vlastný cielený detail pre preukázateľne prekrytú udalosť.
const FAST_LAYER_SEC = 30;
// Detail, ktorý cieľ nepotvrdil (zápas je live/suspend/mimo prematch), sa neopakuje skôr – inak by fast
// vrstva slučkovala na mŕtvom zápase, kým ho overlap signál nezahodí. Úspech pauzu zruší.
const FAST_RETRY_SEC = 60;
const MKEEP = 1000;                 // strop držaných trhov na zápas (ohraničená pamäť aj pri 150–400+ čiarach)
// Natívne id ako Python `ext_id`: konečné číslo alebo neprázdny text; inak null.
const extIdVal = v => (typeof v === 'number' && Number.isFinite(v)) || (typeof v === 'string' && v !== '') ? v : null;
// Kľúč inštancie trhu v rámci zápasu, bajtovo zhodný s Python `mapping.market_key` (prefix `fid:` pridáva Python).
// Naživo je `market.extId == template.extId`, preto neprázdne `specifiers` patria do kľúča (inak všetky alternatívne
// čiary toho istého trhu kolidujú na `mkt<extId>`). Prázdny/whitespace špecifikátor -> `mkt<extId>`.
export const mkeyOf = (tplExtId, spec, mktExtId) => {
  const clean = String(spec ?? '').trim().replace(/\|/g, '/');
  const m = extIdVal(mktExtId);
  if (m !== null) return clean ? 'mkt' + m + ':' + clean : 'mkt' + m;
  const t = extIdVal(tplExtId);
  return 'tpl' + (t === null ? 'na' : t) + ':' + clean;
};
// Dve inštancie tej istej natívnej identity sa smú zlúčiť len keď majú rovnaký stav, šablónu, špecifikátory
// aj výbery s cenami. Inak je to rozpor a ani jedna nie je dôkaz (Python `fixture_markets`).
const sameMarket = (a, b) => a.status === b.status && a.tpl === b.tpl && a.spec === b.spec
  && a.sels.size === b.sels.size
  && [...a.sels].every(([k, v]) => { const w = b.sels.get(k); return w && w.active === v.active && w.odds === v.odds; });
// Trhy JEDNEJ odpovede: kľúč inštancie -> {at, status, tpl, spec, sels}. Výber bez natívneho ID sa
// nezaznamená – meno nie je identita a nesmie sa použiť ako presný dôkaz.
const rowMarkets = (row, at) => {
  const out = new Map();
  if (!row || typeof row !== 'object' || !Array.isArray(row.group)) return out;
  for (const g of row.group) if (g && Array.isArray(g.templates)) for (const t of g.templates) {
    if (!t || !Array.isArray(t.markets)) continue;
    for (const m of t.markets) {
      if (!m || typeof m !== 'object') continue;
      const key = mkeyOf(t.extId, m.specifiers, m.extId);
      const sels = new Map();
      for (const o of Array.isArray(m.outcomes) ? m.outcomes : []) {
        const oid = extIdVal(o && o.extId);
        if (oid === null) continue;
        sels.set(String(oid), {active: !!(o && o.active), odds: o && o.odds});
      }
      const rec = {at, status: String(m.status || ''), tpl: String(extIdVal(t.extId) ?? ''),
        spec: String(m.specifiers ?? '').trim(), sels};
      const prev = out.get(key);
      if (!prev) out.set(key, rec);
      else if (prev.conflict || !sameMarket(prev, rec)) out.set(key, {...rec, sels: new Map(), conflict: true});
    }
  }
  return out;
};

export class StakeCollector {
  // d: {evalAsync(expr) -> text, upload(item), now() s, sleep(ms), plan() -> /api/ingest-wanted, say(...), cfg, load(), save(obj), api?}
  constructor(d) {
    this.d = d;
    const c = d.cfg || {};
    // Bezpečný strop tempa: min(autorizácia, operátor, technický) zo zdieľanej konfigurácie; legacy fallback
    // režim bookmaker-config pozná len legacy_operating_rps, preto sa vždy uplatní autorizovaný a technický strop.
    // Bez čitateľnej zdieľanej konfigurácie fail-closed na dokumentovaný interný rozpočet 1 rps (source_budgets.json:
    // stake authorized_max_rps = 1.0) – neznáma autorizácia nikdy nepovolí viac.
    let central = null;
    if (c.bookmakers_central && typeof c.bookmakers_central === 'object') {
      central = c.bookmakers_central;
    } else {
      try {
        central = loadBookmakerConfig({configPath: c.bookmakers_config, legacyCfg: c}).bookmakers?.stake || null;
      } catch (_) { central = null; }
    }
    const fin = v => v !== null && v !== undefined && v !== '' && Number.isFinite(Number(v)) ? Number(v) : null;
    const bounds = central ? [central.authorized_max_rps, central.technical_max_rps, central.effective_ceiling_rps].map(fin).filter(v => v !== null) : [];
    this.configError = central ? '' : 'zdieľaná konfigurácia nečitateľná – tempo fail-closed na 1/s';
    const hardSafe = Math.max(0, bounds.length ? Math.min(...bounds) : 1);
    const knob = fin(c.stake_rps);
    const initBase = fin(central && central.initial_rps) ?? 1;
    // Centrálna konfigurácia je autoritatívna: legacy knob stake_rps platí len bez centrály.
    const initial = Math.min(hardSafe, Math.max(0.2, central ? initBase : (knob ?? initBase)));
    // Adaptívny strop štartuje na effektívnom strope (nie initial): učenie smie narásť na schválený obal
    // a persistovaný strop regulátora nie je skryto orezaný. Bez centrály ostáva konzervatívny initial.
    // R20: zdieľané kľúče AdaptiveRate (180 s / 1 okno / +20 % / +0.75) – v centrálnom režime nepreberá legacy 900 s.
    const rateCfg = {...c, stake_initial_rps: initial, stake_hard_max_rps: hardSafe,
      stake_adaptive_ceiling_rps: central ? hardSafe : initial,
      stake_rate_window_sec: central ? (fin(central.adaptive_window_sec ?? central.window_sec ?? central.adaptive_rate?.window_sec) ?? 180) : (fin(c.stake_rate_window_sec) ?? 180),
      stake_ramp_windows: central ? (fin(central.ramp_windows ?? central.adaptive_rate?.ramp_windows) ?? 1) : (fin(c.stake_ramp_windows) ?? 1),
      stake_ramp_factor: central ? (fin(central.ramp_factor ?? central.adaptive_rate?.ramp_factor) ?? 1.20) : (fin(c.stake_ramp_factor) ?? 1.20),
      stake_ramp_add: central ? (fin(central.ramp_add ?? central.adaptive_rate?.ramp_add) ?? 0.75) : (fin(c.stake_ramp_add) ?? 0.75)};
    this.adaptive = new AdaptiveRate({...d, cfg: rateCfg}, 'stake', initial, 1, hardSafe);
    if (d.networkPaced) this.networkPaced = true;   // echo pre main.mjs: kolektor networkPaced reálne implementuje
    this.freshnessMode = String(c.freshness_mode || (central && central.freshness_mode) || 'legacy');
    const ttlOverride = fin(c.candidate_ttl_sec);
    this.candidateTtlSec = ttlOverride !== null && ttlOverride > 0 ? ttlOverride
      : (this.freshnessMode === 'unified_300s' ? UNIFIED_MAX_AGE : PRE_MAX_AGE);
    this.explicitWorkers = fin(c.stake_workers);
    this.configuredWorkers = fin(c.stake_workers ?? (central && central.workers));
    this.discSec = Math.max(120, Number(c.stake_disc_sec) || DISCOVERY_SEC);
    this.maxPages = Math.min(MAX_PAGES, Math.max(1, Number(c.stake_pages) || MAX_PAGES));
    this.pagesAhead = Math.min(8, Math.max(1, Number(c.stake_pages_ahead) || 2));
    this.sportFilter = Array.isArray(c.stake_sports) && c.stake_sports.length ? new Set(c.stake_sports.map(String)) : null;
    const st = (d.load && d.load()) || {};
    this.blockedUntil = Number(st.blockedUntil) || 0;
    // Katalóg: šport -> {at, esport, capped}; turnaj key "sport|cat/tour" -> meta; zápas id -> odkaz na turnaj.
    this.sports = new Map();
    this.tours = new Map();           // key -> {sport, category, tournament, id, name, fixtureCount, passAt, passStarted, pagesDone, lastEnd, evalCache}
    this.fxIndex = new Map();         // fixture id (string) -> {slug, key, start, at}
    this.tourFx = new Map();          // key -> Set(fixture id) – zrkadlo fxIndex pre rýchle skórovanie
    this.busy = new Set();            // pool kľúče práve vykonávanej/čakajúcej práce (výber ich preskočí)
    this.probe = {at: 0, ok: false};
    this.lastProbe = 0;

    this.lanes = {scored: 0, background: 0, discovery: 0, verify: 0, fast: 0};
    this.missedNow = 0;
    this.gaps = new Set();
    this.pool = null; this.poolSize = 0;
    this.fastScan = 0; this.fastPick = null;   // cache najstaršej prekrytej udalosti pre fast layer
    this.ewmaRtt = 0.25;
    this.verifyWanted = new Map();    // ID -> počet aktívnych C4 verify požiadaviek čakajúcich na receipt
    this._pagesCache = {at: -Infinity, total: 0};
    this._running = false;
    this._stopCheck = null;
    this._refillTimer = null;
    this._lastPruneAt = 0;
    this._stopped = false;
    this._verifyTimer = null;
    this.verifyPoller = d.api ? this.attachVerifyPoller(d.api) : null;
    this.stat = {ok: 0, fail: 0, timeout: 0, requests: 0, lastOk: 0, lastFail: 0, lastStatus: 0, rounds: 0, roundAt: 0, roundEnd: 0, born: d.now(), err: '',
      discoveries: 0, disc_pages: 0, passes: 0, passes_capped: 0, pages: 0, details: 0, fast: 0,
      verifyOk: 0, verifyFail: 0, notFound: 0, filtered_srl: 0, filtered_rows: 0, outright: 0,
      oversize: 0, invalid: 0, gql_errors: 0};
    this.wrongHost = 0; this.pageFail = 0; this.last = 0;
  }

  // --- infra ---
  get rate() { return this.adaptive.current; }
  blocked() { return this.adaptive.paused() || this.d.now() < this.blockedUntil || siteOff(this.d, 'stake'); }
  get gateway() { return gatewayPlan(this.d.plan && this.d.plan()); }
  // Pozadie vlastnej stránky čerpá ten istý rozpočet (C6): main.mjs volá z traffic flush, adaptive zníži efektívne tempo.
  observeBackground(rps) { if (this.adaptive.setBackground) this.adaptive.setBackground(rps); }
  // Pozadie vlastnej stránky samo prekročilo rozpočet: zberač prestane žiadať (efektívne tempo 0), ale
  // cudzie časovače stránky tým nezastaví – stránku musí zavrieť vlastník (main.mjs / stake-lifecycle).
  backgroundOverBudget() { return (this.adaptive.background || 0) >= this.adaptive.current; }
  recordRtt(sec) { if (Number.isFinite(sec) && sec >= 0) this.ewmaRtt = this.ewmaRtt * 0.8 + sec * 0.2; }
  workers() {
    if (this.explicitWorkers !== null && this.explicitWorkers >= 1) {
      return Math.max(1, Math.min(MAX_WORKERS, Math.floor(this.explicitWorkers)));
    }
    // Option A: centrálna hodnota `workers` je spodná hranica; pri vyššom tempe škálujeme podľa Little's Law
    // (RTT + réžia CDP/fronty) až po MAX_WORKERS pod jedným AdaptiveRate / sieťovým permitom.
    const floor = this.configuredWorkers !== null && this.configuredWorkers >= 1
      ? Math.max(1, Math.min(MAX_WORKERS, Math.floor(this.configuredWorkers))) : 1;
    const rate = Math.max(0, this.adaptive.current || 0);
    const rtt = Math.max(0.2, Math.min(0.8, this.ewmaRtt || 0.25));
    const needed = Math.ceil(Math.max(rate * (rtt + 0.15) * 1.5, rate * 0.6));
    return Math.max(floor, Math.min(MAX_WORKERS, needed));
  }
  ensurePool() {
    const target = this.workers();
    if (!this.pool) {
      this.poolSize = target;
      // Pacing ostáva jediné miesto v gql() -> adaptive.pace(); pool nesmie zdvojiť čakanie.
      this.pool = createWorkerPool({maxWorkers: target, pace: async () => true, maxQueue: 512, now: () => this.d.now()});
    } else if (this.poolSize !== target) {
      // Živá zmena stropu bez `pool.stop()` – rozbehnuté C4 verify/pass úlohy a deduplikácia sa nikdy nezrušia.
      this.poolSize = target;
      this.pool.setMaxWorkers(target);
    }
    return this.pool;
  }
  uploadFull() {
    const q = this.d.uploadQueue;
    return q && (q.up.queue.length * 2 >= q.budget.keep || q.up.bytes * 2 >= q.budget.bytes);
  }
  scheduleRefill() {
    if (!this._running || this._stopped || this._stopCheck?.() || this.blocked() || this._refillTimer) return;
    this._refillTimer = setImmediate(() => {
      this._refillTimer = null;
      if (!this._running || this._stopped || this._stopCheck?.() || this.blocked()) return;
      this.schedule().catch(() => {});
    });
  }
  submit(key, layer, priority, fn) {
    // Všetky úlohy cez jeden pool; `busy` drží výber mimo duplicít (pool dedup je len poistka).
    if (this.busy.has(key)) return null;
    const pool = this.ensurePool();
    this.busy.add(key);
    // Medzi naplánovaním a štartom sa fronta môže zaplniť. Worker nesmie čakať na odoslanie.
    const sub = pool.submit(key, layer === 'publish_verify' ? fn : () => this.uploadFull() ? null : fn(), {layer, priority});
    sub.promise.catch(() => {}).finally(() => {
      this.busy.delete(key);
      this.scheduleRefill();
    });
    return sub;
  }

  // Jediná cesta požiadavky: pacing, STOP pri obmedzení, striktná validácia obálky aj tela.
  // Lokálne odmietnutie je null + timing.unsent; nepatrí medzi chyby stránky ani turnaja.
  async gql(query, variables, layer, timing) {
    if (this.blocked()) return null;
    if (!this.d.networkPaced && !await this.adaptive.pace(() => this.blocked())) return null;
    const started = this.d.now(), kind = layer === 'discovery' ? 'discovery' : 'refresh';
    const attempt = coopAttempt(this);
    const observe = (outcome, retry = 0) => this.adaptive.observe(started, outcome, kind, outcome === 'ok' && this.pressure(), retry);
    let r;
    try {
      // CDP už prenáša text ako JSON. Bežné telo neescapuj a neparsuj druhýkrát.
      const frame = await this.d.evalAsync(fetchExpression(query, variables));
      r = frame.startsWith('+') ? {s: 200, t: frame.slice(1)} : JSON.parse(frame);
    } catch (e) {
      if (attempt?.unsent) {
        if (timing) timing.unsent = true;
        return null;
      }
      // Zastavený sieťový permit (429/backoff/zákaz): zlyhanie čakajúceho workera nie je strata karty ani transient chyba.
      if (this.adaptive.paused() || this.blocked()) return null;
      // CDP_NOT_SENT = požiadavka sa do stránky nedostala (zavretá karta) – nepočíta sa medzi requests stránky.
      if (e?.code !== 'CDP_NOT_SENT') observe('transient');
      this.last = this.d.now(); this.stat.timeout++; this.stat.lastFail = this.last; this.stat.lastStatus = -1; this.pageFail++;
      return null;
    } finally { attempt?.close(); }
    if (r.s === 0 && attempt?.unsent) {
      if (timing) timing.unsent = true;
      return null;
    }
    this.last = this.d.now();
    // Iný hostiteľ = stránka fetch vôbec nespustila (výraz sa vrátil skôr): nie je to požiadavka voči Stake
    // a nesmie sa počítať do vlastného tempa (inak by pozadie karty vyšlo menšie, než je).
    if (r.s === -2) { this.stat.lastStatus = r.s; this.wrongHost++; return null; }
    // Zastavený sieťový permit (`Fetch.failRequest` pri 429/backoff/zákaze): požiadavka na Stake neodišla,
    // nesmie otráviť `AdaptiveRate`, `pageFail`, `stat.requests` ani prepísať `lastStatus`.
    if (r.s === 0 && (this.adaptive.paused() || this.blocked())) return null;
    this.stat.lastStatus = r.s;
    this.stat.requests++;
    if (r.s === -3) { this.stat.oversize++; observe('invalid'); this.stat.fail++; this.stat.err = 'odpoveď nad stropom veľkosti'; return null; }
    const retry = retryAfter(r.retry, this.last);
    let j = null;
    if (r.s === 200) {
      try { j = JSON.parse(r.t); }
      catch (_) { if (looksHtml(r.t)) r.s = 'challenge'; }
      if (Array.isArray(j?.errors)) for (const error of j.errors) {
        const ext = error?.extensions, http = ext?.http?.status;
        const status = restrictedStatus(http) ? http : DENIAL_CODES[ext?.code];
        if (restrictedStatus(status)) { r.s = status; break; }
      }
    }
    if (r.s === 'redirect' || restrictedStatus(r.s)) {
      this.stat.lastStatus = r.s;
      const until = this.last + Math.max(1800, retry);
      if (this.last < this.blockedUntil) {
        if (until > this.blockedUntil) {
          this.blockedUntil = until;
          this.d.save && this.d.save({blockedUntil: this.blockedUntil});
        }
        return null;
      }
      this.blockedUntil = until;
      this.adaptive.restrict(started, kind, Math.max(0.2, this.rate * 0.75), this.blockedUntil);
      this.d.save && this.d.save({blockedUntil: this.blockedUntil});
      await this.d.upload({url: STAKE_ORIGIN + '/__surebet_blocked', body: null, data: {status: r.s, until: this.blockedUntil * 1000}});
      this.d.say && this.d.say('Stake: ' + (r.s === 'challenge' ? 'overovacia stránka' : 'HTTP ' + r.s) + ' – zber zastavený, žiadne opakovanie.');
      return null;
    }
    // Odpoveď servera prerušuje sériu výpadkov karty, aj keď nepotvrdí žiadny kurz.
    if (r.s > 0) this.pageFail = 0;
    if (r.s !== 200) { observe(statusOf(r.s), retry); this.stat.fail++; this.stat.lastFail = this.last; if (r.s === 0) this.pageFail++; return null; }
    if (this.blocked()) return null;       // rozbehnutá odpoveď nesmie po zákaze nahrať ani sa počítať ako použiteľná
    if (Array.isArray(j?.errors) && j.errors.length) {
      // Striktne: akákoľvek chyba poľa znamená, že úplnosť odpovede nie je dokázaná – odpoveď sa nepoužije,
      // ale je VIDITEĽNÁ (nie ticho prázdny zoznam).
      observe('invalid'); this.stat.fail++; this.stat.gql_errors++; this.stat.lastFail = this.last;
      this.stat.err = 'GraphQL errors: ' + j.errors.length;
      return {errors: j.errors, data: j.data};
    }
    // Chýbajúca stránka nie je prázdny turnaj. Over ju pred jediným výsledkom pre AdaptiveRate.
    let missing;
    if (!j?.data || typeof j.data !== 'object' || Array.isArray(j.data)) missing = 'data';
    else if ((query === Q_FULL || query === Q_FULL_P) && !Array.isArray(j.data.slugTournament?.fixtureList))
      missing = j.data.slugTournament ? 'fixtureList turnaja' : 'slugTournament';
    if (missing) {
      observe('invalid'); this.stat.fail++; this.stat.invalid++; this.stat.lastFail = this.last;
      this.stat.err = 'GraphQL: chýba ' + missing;
      return null;
    }
    if (attempt && timing) {
      if (!(Number.isFinite(attempt.at) && started <= attempt.at && attempt.at <= this.last)) return null;
      timing.at = attempt.at;
    }
    observe('ok'); this.stat.ok++; this.stat.lastOk = this.last; this.stat.err = '';
    // networkPaced (CDP): RTT kŕmi výhradne transportný pozorovateľ na meranej odpovedi (transport-timing.mjs);
    // wall stena obsahuje čakanie rozpočtu a do Littleho zákona workerov sa nikdy nemieša. Legacy si wall necháva.
    if (!this.d.networkPaced) this.recordRtt(Math.max(0, this.d.now() - started));
    return j.data;
  }

  // --- objavovanie športov a turnajov ---
  sportList() {
    // Dokázaný inventár + objavené slugy. Operátorský filter len zužuje, nikdy nerozširuje.
    const all = new Set([...KNOWN_SPORTS, ...this.sports.keys()]);
    if (!this.sportFilter) return [...all];
    return [...all].filter(s => this.sportFilter.has(s));
  }
  discoveryNeed(now) {
    if (this.busy.has('discovery')) return false;
    // Medzera medzi dávkami objavovania: prechody turnajov (ceny) sa vždy dostanú k rozpočtu.
    if (now < (this.discNext || 0)) return false;
    if (!this.lastProbe || now - this.lastProbe >= this.discSec) return true;
    for (const s of this.sportList()) if (now - ((this.sports.get(s) || {}).at || 0) >= this.discSec) return true;
    return false;
  }
  async probeSports() {
    // Esport slugy: jediný doložený tvar (M/A) `sportList(type:active, sportType:esport, limit:60)`.
    // Zamietnutie alebo plný zoznam = viditeľná medzera v pokrytí, nikdy nie vymazanie športu.
    const previous = this.lastProbe, timing = {};
    this.lastProbe = this.d.now();
    if (this.blocked()) return;
    const data = await this.gql(Q_ESPORTS, {}, 'discovery', timing);
    if (timing.unsent) this.lastProbe = previous;
    if (!data || data.errors) return;
    const list = data.sportList;
    if (!Array.isArray(list)) return;
    this.probe = {at: this.d.now(), ok: true};
    if (list.length >= 60) this.gaps.add('esport_list_capped'); else this.gaps.delete('esport_list_capped');
    for (const row of list) {
      const slug = row && row.slug;
      if (SLUG.test(String(slug || '')) && !this.sports.has(slug) && !KNOWN_SPORTS.includes(slug)) {
        this.sports.set(slug, {at: 0, esport: true});
        this.d.say && this.d.say('Stake: objavený esport šport ' + slug + '.');
      }
    }
  }
  async discover(sport) {
    const entry = this.sports.get(sport) || {at: 0, esport: false};
    if (!this.sports.has(sport)) this.sports.set(sport, entry);
    const seen = new Set();
    let pages = 0, srl = 0, ok = false, capHit = false;
    for (let page = 0; page < MAX_DISC_PAGES; page++) {
      if (this.blocked()) break;
      if (this.uploadFull()) return false;
      const timing = {};
      const data = await this.gql(Q_DISCOVER, {sport, offset: page * DISC_LIMIT}, 'discovery', timing);
      if (timing.unsent) return false;
      if (!data || data.errors) break;
      const sp = data.slugSport;
      // null slugSport = neznámy/prázdny slug (M: `if (!sp) return {sport: null}`), nie chyba schémy:
      // turnaje športu sa nemažu (neúplnosť nie je dokázaná), len sa označí medzera.
      if (!sp) { this.gaps.add('discover_empty:' + sport); break; }
      const list = sp.tournamentList;
      if (!Array.isArray(list)) { this.gaps.add('discover_empty:' + sport); break; }
      ok = true; pages++;
      capHit = list.length >= DISC_LIMIT;
      for (const t of list) {
        const tsl = String(t && t.slug || '');
        const cat = String(t && t.category && t.category.slug || '');
        if (!SLUG.test(cat) || !SLUG.test(tsl)) continue;
        if (SRL_RE.test(tsl) || SRL_RE.test(cat) || SRL_RE.test(sport)) { srl++; continue; }
        const key = sport + '|' + cat + '/' + tsl;
        seen.add(key);
        const prev = this.tours.get(key);
        this.tours.set(key, {
          sport, category: cat, tournament: tsl,
          id: t.id ?? null, name: t.name ?? null,
          categoryName: (t.category && t.category.name) ?? null,
          // `fixtureCount` chýbajúce/null nie je autoritatívna nula: bez neho sa úplnosť prechodu nedá
          // preukázať, takže Python nesmie z počtu odvodiť odstránenie (null namiesto 0).
          fixtureCount: Number.isSafeInteger(t && t.fixtureCount) && t.fixtureCount >= 0 ? t.fixtureCount : null,
          passAt: prev ? prev.passAt : 0, passStarted: prev ? prev.passStarted : 0,
          pagesDone: prev ? prev.pagesDone : 0, lastEnd: prev ? prev.lastEnd : '',
          pageYield: prev?.pageYield || 0,
          evalCache: prev ? prev.evalCache : null,
          passFail: prev ? (prev.passFail || 0) : 0, passFailAt: prev ? (prev.passFailAt || 0) : 0,
        });
      }
      if (!capHit) break;
    }
    this.stat.filtered_srl += srl;
    if (!ok) { this.gaps.add('discover_empty:' + sport); return false; }
    this.gaps.delete('discover_empty:' + sport);
    entry.at = this.d.now();
    entry.capped = capHit;
    this.stat.disc_pages += pages;
    if (capHit) this.gaps.add('discover_capped:' + sport); else this.gaps.delete('discover_capped:' + sport);
    // Zmiznuté turnaje: len pri úspešnej NEODREZANEJ discovery je neprítomnosť dôkaz konca turnaja.
    if (!capHit) for (const key of [...this.tours.keys()]) {
      if (key.startsWith(sport + '|') && !seen.has(key)) {
        this.tours.delete(key);
        for (const id of this.tourFx.get(key) || []) this.fxIndex.delete(id);
        this.tourFx.delete(key);
      }
    }
    this.stat.discoveries++;
    return true;
  }
  async discovery() {
    // Objavovanie je ohraničená dávka: najviac esport sonda + JEDEN meškajúci šport, potom povinná
    // medzera (`discNext`). Dávka nikdy nezaberie rozpočet na celé minúty – ceny turnajov sa plánujú
    // medzi dávkami – a opakované zlyhanie objavovania sa nereťazí v každom kole slučky.
    this.lanes.discovery++;
    const n0 = this.d.now();
    if (!this.lastProbe || n0 - this.lastProbe >= this.discSec) await this.probeSports();
    // Spravodlivá rotácia: vždy splatný šport s najstarším POKUSOM (nie úspechom). Trvalé zlyhanie
    // prvého športu tak nevie uviaznuť chvost – každý pokus posunie šport na koniec radu.
    let pick = null, oldest = Infinity;
    for (const sport of this.sportList()) {
      const entry = this.sports.get(sport);
      if (entry && n0 - (entry.at || 0) < this.discSec) continue;
      const a = entry ? (entry.attemptAt || 0) : 0;
      if (a < oldest) { oldest = a; pick = sport; }
    }
    if (pick && !this.blocked()) {
      const entry = this.sports.get(pick) || {at: 0, esport: false};
      if (!this.sports.has(pick)) this.sports.set(pick, entry);
      entry.attemptAt = this.d.now();                       // pokus, nie úspech: rotácia platí aj pri chybe
      await this.discover(pick);
    }
    const end = this.d.now();
    // Medzera rastie s trvaním dávky (viac strán = dlhšia pauza): objavovanie zostane menšinovým
    // podielom rozpočtu a prechody turnajov sa medzi dávky vždy dostanú.
    this.discNext = end + Math.max(3, 2 * (end - n0));
  }

  // --- plánovanie ---
  meta(key) {
    const t = this.tours.get(key);
    return {
      id: t ? t.id ?? null : null, slug: t ? t.tournament : null, name: t ? t.name ?? null : null,
      category: {slug: t ? t.category : null, name: t ? t.categoryName ?? null : null},
      fixtureCount: t ? t.fixtureCount ?? null : null,
    };
  }
  tierOf(overlap, id, fx) {
    const a = overlapTier(overlap, id);
    if (a !== 'unmatched') return a;
    return fx && fx.slug ? overlapTier(overlap, fx.slug) : 'unmatched';
  }
  // Prepočet cieľa/váhy turnaja najviac raz za GOAL_CACHE_SEC – overlap sa mení zvolna, horizonty tiež.
  totalTourPages(now) {
    if (now - this._pagesCache.at < 1) return this._pagesCache.total;
    let total = 0;
    for (const t of this.tours.values()) total += Math.max(1, t.pagesDone || 1);
    this._pagesCache = {at: now, total};
    return total;
  }
  evalTour(key, now, overlap) {
    const t = this.tours.get(key);
    if (!t) return {goal: HORIZON_GOALS.unmatched_bg, weight: 1, minStart: null, background: true, yieldW: 1};
    if (t.evalCache && now - t.evalCache.at < GOAL_CACHE_SEC
        && (t.evalCache.minStart === null || t.evalCache.minStart > now)) return t.evalCache;
    let best = Infinity, weight = 1, minStart = null, background = true;
    // Odhad výťažnosti z posledných vlastných pozorovaní: použiteľné natívne trhy na stránku turnaja.
    // Bez akéhokoľvek pozorovania neutrálne 1.0; staré pozorovania (> 3× TTL) sa nerátajú, takže turnaj,
    // ktorý sa nedá potvrdiť, si vysoký faktor neudrží a nikdy nemonopolizuje výber.
    let yieldSum = 0, yieldObs = 0;
    for (const id of this.tourFx.get(key) || []) {
      const fx = this.fxIndex.get(id);
      if (!fx) continue;
      // Začatý (live) zápas je pre prematch mŕtvy: nesmie tvoriť cieľ, váhu ani horizont turnaja,
      // inak by sa rozpočet pálil na udalostiach, ktoré už nemajú prematch hodnotu.
      if (fx.start !== null && fx.start <= now) continue;
      if (typeof fx.useful === 'number' && fx.at && now - fx.at <= 3 * this.candidateTtlSec) {
        yieldSum += fx.useful; yieldObs++;
      }
      const horizon = (fx.start ?? Infinity) - now;
      let base = horizon <= 3600 ? HORIZON_GOALS.lt_1h : horizon <= 21600 ? HORIZON_GOALS.h1_6
        : horizon <= 86400 ? HORIZON_GOALS.h6_24 : HORIZON_GOALS.gt_24h;
      if (!Number.isFinite(fx.start) || fx.start === null) base = HORIZON_GOALS.unmatched_bg;
      // Boost (C4) je súčasťou overlap signálu (`overlapTier` -> active_arb) a platí aj keď je signál stale,
      // lebo boost je samostatná spätná väzba scannera. Bez boostu stale signál = normálne pozadie.
      const boosted = !!(overlap.boostSet && overlap.boostSet.has(String(id)));
      const tier = overlap.stale && !boosted ? 'unmatched' : this.tierOf(overlap, id, fx);
      if (refreshPriority(overlap, id) || (fx.slug && refreshPriority(overlap, fx.slug))) background = false;
      // Kanonický server multiplier (verified-only, rodiny trhov); boost aj pri stale (0.35),
      // slug fallback pre cudzie-formát ID cez fx.slug. Zastaraný signál bez boostu = pozadie.
      let factor = overlapFactor(overlap, String(id));
      if (factor === 1 && fx && fx.slug) factor = overlapFactor(overlap, fx.slug);
      base = Math.max(15, base * factor);
      if (factor === 1 && overlap.stale && !boosted) base = Math.min(base, HORIZON_GOALS.unmatched_bg);
      const w = tier === 'active_arb' ? 8 : tier === 'high_overlap' ? 4 : tier === 'overlap' ? 2 : 1;
      if (w > weight) weight = w;
      if (base < best) best = base;
      if (fx.start !== null && (minStart === null || fx.start < minStart)) minStart = fx.start;
    }
    const pages = Math.max(1, t.pagesDone || 1);
    // Len neprekrytá jednostránková ponuka. Pri rovnakej cene stránky rozdeľuj frekvenciu
    // podľa √počtu otvorených trhov (16 → 120 s, 64 → 60 s), ale s podlahou odvodenou od
    // dostupnej kapacity (`totalPages / (effRps * 0.5)`), aby vysoký post-R19 yield nepreťažil rozpočet.
    if (background && !overlap.stale) best = HORIZON_GOALS.unmatched_bg;
    else if (background && this.freshnessMode === 'unified_300s' && t.pageYield > 0 && minStart !== null) {
      const effRps = Math.max(0.5, this.adaptive.effective ? this.adaptive.effective() : this.rate);
      const bgFloor = Math.max(45, Math.min(HORIZON_GOALS.gt_24h, this.totalTourPages(now) / Math.max(0.5, effRps * 0.5)));
      const byYield = HORIZON_GOALS.h1_6 * Math.sqrt(64 / t.pageYield);
      best = Math.min(best, Math.max(bgFloor, byYield));
    }
    const yieldW = !yieldObs ? 1 : Math.min(1.5, Math.max(0.7, 1 + (yieldSum / pages - 16) / 160));
    const out = {at: now, goal: Number.isFinite(best) ? best : HORIZON_GOALS.unmatched_bg, weight, minStart, background, yieldW};
    t.evalCache = out;
    return out;
  }
  // Odstup po zlyhaní prvej stránky turnaja: rastúci (5 s → 10 → 20 → …), ohraničený 60 s. Vzťahuje sa
  // na každý výber prechodu turnaja – aj na konverziu fast detailu na prechod – nie len na skórovanie.
  passCooledDown(t, now) {
    return (t.passFail || 0) > 0 && now - (t.passFailAt || 0) < Math.min(60, 5 * 2 ** (t.passFail - 1));
  }
  pickJob(now, spareWorker = true) {
    if (this.discoveryNeed(now)) return {kind: 'discovery'};
    const overlap = overlapSnapshot(this.d.plan(), 'stake');
    let best = null, bestScore = 0, bestCritical = null, bestCriticalScore = 0, oldestBg = null, oldestBgAge = -1, missed = 0;
    let spare = null, spareYield = 0;
    let nextDue = null, slack = Infinity;
    for (const [key, t] of this.tours) {
      if (this.busy.has('pass:' + key)) continue;
      const ev = this.evalTour(key, now, overlap);
      const last = t.passAt || 0;
      const age = last ? now - last : Infinity;
      const effAge = last ? age : 1e9;                 // nikdy neprejdený turnaj = najviac mešká
      if (last && now - last < RETRY_SEC) continue;
      // Odstup po zlyhaní prvej stránky (žiadna použiteľná stránka): rastúci, ohraničený 60 s –
      // pretrvávajúci mŕtvy turnaj nemôže vyhladovať ostatné, ale nikdy sa nevykazuje navždy.
      if (this.passCooledDown(t, now)) continue;
      const due = !last || effAge >= Math.min(ev.goal, this.candidateTtlSec);
      if (!due) {
        if (!spareWorker || !t.pageYield || ev.minStart === null) continue;
        // Opačný smer deduplikácie fast vrstvy: detail už môže čakať v poole.
        let covered = false;
        for (const job of this.busy) {
          if (job.startsWith('detail:') && this.fxIndex.get(job.slice(7))?.key === key) {
            covered = true;
            break;
          }
        }
        if (covered) continue;
        // Len posledná úplná, užitočná jednostránková ponuka a skutočne voľný worker.
        // Najbližší termín má prednosť pred bonusom, nikdy nie pred splatnou prácou.
        const left = ev.goal - age;
        if (this.freshnessMode === 'unified_300s' && left <= Math.min(5, ev.goal / 10) && left < slack) {
          nextDue = key; slack = left;
        }
        // Voľný worker: hustá, naposledy úplná stránka môže obnoviť viac cien než čakanie na horizont.
        // 16 trhov → 180 s; štvornásobná výťažnosť polovičný interval, nikdy skôr než za 30 s.
        if (t.pageYield > spareYield
            && age >= Math.max(FAST_LAYER_SEC, HORIZON_GOALS.gt_24h * Math.sqrt(16 / t.pageYield))) {
          spare = key; spareYield = t.pageYield;
        }
        continue;
      }
      if (last && effAge > ev.goal) missed++;
      if (last && ev.background && !overlap.stale) {
        if (effAge > oldestBgAge) { oldestBgAge = effAge; oldestBg = key; }
        continue;
      }
      const horizon = ev.minStart !== null ? ev.minStart - now : null;
      const horizonW = horizon !== null && horizon >= 0 ? (horizon <= 1800 ? 1.6 : horizon <= 7200 ? 1.25 : 1) : 1;
      const sc = ev.weight * (1 + effAge / Math.max(1, ev.goal)) * horizonW * (ev.yieldW || 1);
      if (sc > bestScore) { bestScore = sc; best = key; }
      const criticalAge = Math.min(this.candidateTtlSec * 0.8, Math.max(ev.goal * 2, 90));
      if ((!last || effAge >= criticalAge) && sc > bestCriticalScore) { bestCriticalScore = sc; bestCritical = key; }
    }
    this.missedNow = missed;
    // Fast layer (C5 `fast_layer / overlap_high`): preukázateľne prekrytá udalosť dostane vlastný cielený
    // detail skôr, než sa obnoví celý turnaj – jedna úloha na výber, cez ten istý rozpočet. Skenujú sa len
    // udalosti zo spoločného overlap/boost signálu a najviac raz za sekundu (signál má tisíce položiek).
    let fast = null;
    {
      if (now - this.fastScan >= 1) {
        this.fastScan = now; this.fastPick = null;
        let fastRank = -Infinity;
        const ids = new Set([...(overlap.stale ? [] : Object.keys(overlap.fixtures)), ...overlap.boostSet]);
        for (const id of ids) {
          const fx = this.fxIndex.get(String(id));
          if (!fx || this.busy.has('detail:' + id)) continue;
          // Turnaj zápasu sa práve prechádza: stránky potvrdia trhy samy, fast detail by bola duplicitná práca.
          if (this.busy.has('pass:' + fx.key)) continue;
          // Detail, ktorý cieľ nepotvrdil (zápas je live/mimo prematch), má povinnú pauzu: bez nej by
          // fast vrstva páľovala rozpočet v opakujúcej sa slučke na udalosti, ktorá sa nezmení.
          if (fx.fastFailAt && now - fx.fastFailAt < FAST_RETRY_SEC) continue;
          // Začatý zápas nemá prematch význam: žiadny detail, ani keď overlap signál mešká za koncom zápasu.
          if (fx.start !== null && fx.start <= now) continue;
          const tier = this.tierOf(overlap, id, fx);
          if (tier !== 'active_arb' && tier !== 'high_overlap') continue;
          const horizon = fx.start !== null ? fx.start - now : Infinity;
          const threshold = tier === 'active_arb' ? FAST_LAYER_SEC
            : horizon <= 3600 ? FAST_LAYER_SEC
            : horizon <= 21600 ? 45 : 60;
          const age = now - (fx.at || 0);
          if (age < threshold) continue;
          const rank = (tier === 'active_arb' ? 1e6 : 0) + (age - threshold);
          if (rank > fastRank) { fastRank = rank; this.fastPick = {id: String(id), key: fx.key, tier, threshold, age}; }
        }
      }
      const pick = this.fastPick;
      const pickFx = pick && this.fxIndex.get(pick.id);
      if (pick && pickFx && !this.busy.has('detail:' + pick.id)
          && !this.busy.has('pass:' + pick.key)
          && !(pickFx.start !== null && pickFx.start <= now)
          && (!pickFx.fastFailAt || now - pickFx.fastFailAt >= FAST_RETRY_SEC)
          && now - (pickFx.at || 0) >= pick.threshold) fast = {id: pick.id, key: pick.key, tier: pick.tier};
    }
    // Fast detail vlastného turnaja je duplicitný, keď je turnaj jednostránkový a viaczápasový
    // s odstupom aspoň FAST_LAYER_SEC: prechod stojí rovnako (1 požiadavka), potvrdí všetky zápasy
    // aj `passAt`. Viacstránkový alebo jednozápasový turnaj zostáva pri cielenom detaile; verify sa nemení.
    let preferPass = false;
    if (fast) {
      const t = this.tours.get(fast.key);
      if (t) {
        const size = this.tourFx.get(fast.key)?.size || 0;
        const last = t.passAt || 0;
        const effAge = last ? now - last : 1e9;
        const batchReady = !last || effAge >= FAST_LAYER_SEC;
        if ((t.pagesDone || 0) === 1 && size >= 2 && batchReady && !this.passCooledDown(t, now)) preferPass = true;
      }
    }
    if (!best && !oldestBg && !fast) {
      const key = nextDue ?? spare;
      return key ? {kind: 'pass', key, lane: 'spare'} : null;
    }
    let job;
    if (preferPass) job = {kind: 'pass', key: fast.key, lane: 'refresh'};
    else if (fast && fast.tier === 'active_arb') job = {kind: 'detail', id: fast.id, key: fast.key, lane: 'fast'};
    else if (bestCritical) job = {kind: 'pass', key: bestCritical, lane: 'refresh'};
    else if (fast) job = {kind: 'detail', id: fast.id, key: fast.key, lane: 'fast'};
    else if (best) job = {kind: 'pass', key: best, lane: 'refresh'};
    else job = {kind: 'pass', key: oldestBg, lane: 'background'};
    // Turnaj bez overlap záznamu je background bez ohľadu na to, prečo vyhral skóre (boost je active_arb).
    const isBg = job.kind === 'pass' && this.evalTour(job.key, now, overlap).background ? 1 : 0;
    this.lanes[isBg ? 'background' : job.kind === 'detail' ? 'fast' : 'scored']++;
    return job;
  }

  // --- prechod turnaja (ceny aj katalóg; stránky po 50) ---
  async pass(key) {
    const t = this.tours.get(key);
    if (!t) return false;
    const sport = t.sport, category = t.category, tournament = t.tournament;
    const n0 = this.d.now();
    const {passStarted, pageYield: previousYield} = t;
    t.passStarted = n0;
    t.pageYield = 0;
    const gw = this.gateway, pages = gw ? this.maxPages : 1, token = Math.round(n0 * 1000);
    let pageYield = 0, whole = false, pageCount = 0;
    for (let i = 0; i < pages; i++) {
      if (this.blocked()) break;
      // Neuzavri čiastočný prechod ani neposúvaj passAt. Po odľahčení začni novým tokenom.
      if (this.uploadFull()) return false;
      const timing = {at: this.d.now()};
      // Prvá stránka bez offsetu; pri ďalších stránkach chyba nesmie autorizovať odstránenie.
      const query = gw && i > 0 ? Q_FULL_P : Q_FULL;
      const data = await this.gql(query, {sport, category, tournament, ...(gw && i > 0 ? {offset: i * PAGE} : {})}, 'refresh', timing);
      if (!pageCount && timing.unsent) {
        t.passStarted = passStarted;
        t.pageYield = previousYield;
        return false;
      }
      if (!data || data.errors) break;
      const started = timing.at;
      const list = data.slugTournament.fixtureList;
      const valid = [], seenId = new Map(), conflicts = [];
      for (const f of list) {
        if (!validRow(f)) { this.stat.filtered_rows++; continue; }
        const id = String(f.id);
        const first = seenId.get(id);
        if (first) {
          // Brána musí vidieť obe protichodné hlavičky, nie druhýkrát potvrdiť ceny.
          if ((first.provider ?? null) !== (f.provider ?? null) || (first.extId ?? null) !== (f.extId ?? null)
              || first.status !== f.status || first.data.isOutright !== f.data.isOutright
              || first.data.__typename !== f.data.__typename)
            conflicts.push(trimFixture({...f, group: []}));
          this.stat.filtered_rows++;
          continue;
        }
        seenId.set(id, f);
        // Outright sa NEZAHADZUJE: Python ho drží v raw a len nezaradí do párovania (iba sa spočíta).
        if (f.data.isOutright === true || f.data.__typename !== 'SportFixtureDataMatch') this.stat.outright++;
        valid.push(f);
      }
      const evidence = this.networkPaced && process.env.SUREBET_COOP_SOCKET ? {requestAt: started} : undefined;
      const fx = valid.map(f => trimFixture(f, evidence));
      fx.push(...conflicts);
      pageCount++;
      this.stat.pages++;
      await this.d.upload({
        url: STAKE_ORIGIN + '/_api/v1/graphql', body: key + '|f',
        data: {sport, path: category + '/' + tournament, light: false, native: true, stake_list_version: 1,
          rows: list.length, fx,
          tournament: this.meta(key),
          ...(gw ? {page: i, more: list.length >= PAGE, pass: token} : {})},
        started_at: started, captured_at: this.d.now(),
      });
      // Katalóg zápas -> turnaj pre verify a overlap plánovanie (čas zo startTime, nestačí slug).
      for (const f of valid) {
        const start = isoMs(f.data && f.data.startTime);
        const id = String(f.id);
        const entry = this.fxIndex.get(id) || {slug: String(f.slug), key, start: null, at: 0};
        entry.slug = String(f.slug); entry.key = key;
        entry.start = Number.isFinite(start) ? start / 1000 : null;
        entry.at = Math.max(entry.at || 0, started);            // vlastné pozorovanie (nie čas prijatia)
        this.fxIndex.set(id, entry);
        this.observeRow(entry, f, started);                     // presné trhy/výbery pre revalidáciu
        if (i === 0 && f.status === 'active' && entry.start > started) pageYield += entry.useful;
        let set = this.tourFx.get(key);
        if (!set) { set = new Set(); this.tourFx.set(key, set); }
        set.add(id);
      }
      if (list.length < PAGE) { whole = true; break; }
    }
    if (whole && pageCount) {
      t.passAt = this.d.now(); t.pagesDone = pageCount; t.lastEnd = 'done';
      t.pageYield = pageCount === 1 ? pageYield : 0;
      t.evalCache = null;
      t.passFail = 0; t.passFailAt = 0;                        // úspech zruší odstup po zlyhaniach
      this.stat.passes++;
      this.gaps.delete('pass_capped:' + key);
    } else if (pageCount) {
      // Prechod ukončený stropom strán alebo zákazom: ceny stránok platia (poslané s more:true), ale bez
      // odstránení; priznaná diera v pokrytí, nie odrezaná snímka.
      this.stat.passes_capped++;
      t.passAt = Math.max(t.passAt || 0, n0); t.lastEnd = this.blocked() ? 'blocked' : 'cap';
      t.evalCache = null;
      if (!this.blocked()) this.gaps.add('pass_capped:' + key);
    } else if (!this.blocked()) {
      // Ani jedna použiteľná stránka (chyba prvej stránky, neznámy turnaj, chýbajúci fixtureList):
      // rastúci odstup pred ďalším pokusom – pretrvávajúce zlyhanie nemôže vyhladovať ostatné turnaje.
      // Zákaz (blocked) sa nepočíta: je to vlastnosť zdroja, nie turnaja.
      t.passFail = (t.passFail || 0) + 1;
      t.passFailAt = this.d.now();
    }
    return pageCount > 0;
  }

  // --- presný dôkaz požadovaného trhu/výberu (nie hocijakého zápasu) ---
  // Najnovšie pozorovanie pre každú inštanciu trhu zápasu: čas požiadavky, stav trhu a aktívne výbery.
  // Drží sa na katalógovom zázname zápasu (`fxIndex`), takže revalidácia vie lokálne povedať, či má
  // presne požadovaný trh/výber, a nie len to, že zápas existuje.
  observeRow(entry, row, at, rows = rowMarkets(row, at)) {
    if (!entry) return;
    const mk = entry.mk || (entry.mk = new Map());
    // Odhad výťažnosti pre plánovanie: počet otvorených trhov s aspoň jedným aktívnym výberom s platnou
    // cenou v TOMTO pozorovaní (rozporné inštancie sa nerátajú – nie sú použiteľný dôkaz).
    let useful = 0;
    for (const rec of rows.values()) {
      if (rec.conflict || rec.status !== 'active') continue;
      for (const s of rec.sels.values()) if (s.active && Number(s.odds) > 1) { useful++; break; }
    }
    entry.useful = useful;
    for (const [key, rec] of rows) {
      const prev = mk.get(key);
      if (prev && prev.at > at) continue;                       // staršie pozorovanie neprepíše novšie
      // Tá istá natívna inštancia v JEDNEJ odpovedi s iným stavom/šablónou/výbermi je rozpor: žiadna
      // nie je dôkaz (rovnako to vyhodnocuje Python v `fixture_markets`).
      const bad = prev && prev.at === at && (prev.conflict === true || !sameMarket(prev, rec));
      mk.set(key, bad ? {...rec, sels: new Map(), conflict: true} : rec);
    }
    // Strop pamäte: na dôkaz sa používajú len čerstvé pozorovania, takže staré kľúče trhov sa zahadzujú.
    // shortcut: drží sa najnovších MKEEP trhov na zápas; pri >400 trhoch na jeden zápas (nedoložené) sa
    // najstaršie prestanú dať dokázať – vtedy treba držať `mk` len pre kandidátov verify.
    if (mk.size > MKEEP) for (const [k, r] of [...mk.entries()].sort((a, b) => b[1].at - a[1].at).slice(MKEEP)) mk.delete(k);
  }
  // Dôkaz presne požadovaných `market_ids`/`selection_ids` z daného pohľadu `view = {at, mk}` (cache alebo
  // práve vrátená odpoveď): trh musí byť otvorený, jeho pozorovanie nesmie byť budúce ani staršie než
  // `maxAge`, každý požadovaný výber musí byť v NIEKTOROM požadovanom trhu aktívny a s platnou cenou.
  // Vyššie vrstvy musia pre ≥2 trhy s výbermi odmietnuť ako nejednoznačné, aby sa `have` nemiešalo.
  proof(view, wantM, wantS, now, maxAge) {
    if (!view) return false;
    if (!wantM.length) {
      if (wantS.length) return false;                           // výber bez trhu nie je dôkaz o trhu
      return Number.isFinite(view.at) && view.at > 0 && view.at <= now && now - view.at <= maxAge;
    }
    const mk = view.mk;
    const have = new Set();
    for (const key of wantM) {
      const rec = mk && mk.get(key);
      if (!rec || rec.conflict || rec.status !== 'active') return false;
      if (!Number.isFinite(rec.at) || rec.at > now || now - rec.at > maxAge) return false;
      for (const [sid, s] of rec.sels) if (s.active && Number(s.odds) > 1) have.add(sid);
    }
    for (const sid of wantS) if (!have.has(sid)) return false;
    return true;
  }

  // --- verify: cielená revalidácia jedného zápasu ---
  resolveFixture(fixtureId) {
    // Gateway posiela contract fixture_id = natívne id zápasu (reťazec; môže byť opaque/UUID/číslo),
    // prípadne slug zo staršej exportnej identity. Porovnáva sa vždy String(id), nikdy nie podobná cena.
    const raw = String(fixtureId ?? '');
    const fid = raw.startsWith('stake:') ? raw.slice(6) : raw;
    if (this.fxIndex.has(fid)) return {id: fid, ...this.fxIndex.get(fid)};
    for (const [id, fx] of this.fxIndex) if (fx.slug === fid) return {id, ...fx};
    return null;
  }
  async execDetail(found, {waitForReceipt = false, timing = {}} = {}) {
    timing.at = this.d.now();
    const cur = this.fxIndex.get(found.id);
    if (cur) cur.detailStarted = Math.max(cur.detailStarted || 0, timing.at);
    const data = await this.gql(Q_DETAIL, {f: found.slug}, 'refresh', timing);
    if (!data || data.errors) return null;
    const started = timing.at;
    const f = data.slugFixture;
    // Dôkaz presne požadovaného zápasu: musí sediať natívne id AJ slug. Chýbajúce id v odpovedi nie je
    // dôkaz (zhoda textu mena nestačí) – `slugFixture` musí vrátiť ten istý zápas, ktorý sme žiadali.
    if (!f || String(f.id ?? '') !== found.id || String(f.slug) !== found.slug) return null;
    if (!validRow(f)) return null;
    // PREMATCH open: rovnaké pravidlo ako Python `fixture_status` – len stav `active` je prematch;
    // `live` patrí inam a `suspended`/neznámy stav nepotvrdzuje nič.
    if (String(f.status ?? '').trim().toLowerCase() !== 'active') return null;
    const fx = trimFixture(f, this.networkPaced && process.env.SUREBET_COOP_SOCKET ? {requestAt: started} : undefined);
    // Cesta sa odvodzuje z kľúča katalógu (`sport|kategória/turnaj`), aby detail vždy niesol platný
    // `path` aj keď sa medzitým turnaj z katalógu vypratal (Python cestu validuje).
    const [sport, tail] = String(found.key).split('|');
    const [category, tournament] = String(tail || '').split('/');
    // Synchrónne `waitForReceipt: true` len pre explicitný C4 verify (alebo súbežne povýšený detail),
    // NIE pre bežný `fast`-lane detail – inak fronta nahrávania zablokuje Stake workery.
    const needReceipt = waitForReceipt === true || (this.verifyWanted.get(found.id) || 0) > 0;
    const payload = {
      url: STAKE_ORIGIN + '/_api/v1/graphql', body: found.key + '|v',
      data: {sport: sport || '', path: (category || '') + '/' + (tournament || ''), light: false, native: true, detail: true, rows: 1,
        fx: [fx], tournament: this.meta(found.key)},
      started_at: started, captured_at: this.d.now(),
    };
    const delivered = needReceipt
      ? await this.d.upload(payload, {waitForReceipt: true})
      : await this.d.upload(payload);
    if (delivered === false) return null;
    this.stat.details++;
    // Vlastné pozorovanie detailu: čerstvosť, cache trhov aj dôkaz z TOHTO objektu (nie z porovnania časov).
    const mk = rowMarkets(f, started);
    const entry = this.fxIndex.get(found.id);
    if (entry) {
      entry.at = Math.max(entry.at || 0, started);
      entry.detailAt = started; entry.detailEnd = this.d.now(); entry.detailMk = mk; entry.detailReceipt = needReceipt;
      this.observeRow(entry, f, started, mk);
    }
    return {at: started, mk, receiptConfirmed: needReceipt};
  }
  async verifyFixture(item) {
    const fid = item && (item.fixture_id ?? item.id);
    if (fid === null || fid === undefined || fid === '') return {ok: false, status: 'invalid_request', deduplicated: false};
    if (this.blocked()) return {ok: false, status: 'source_unavailable', deduplicated: false};
    const attemptAt = this.d.now();                    // začiatok tohto pokusu (nie čas požiadavky voči Stake)
    const deadline = Number.isFinite(item.deadline_at) ? item.deadline_at : Infinity;
    if (attemptAt >= deadline) return {ok: false, status: 'timeout', deduplicated: false};
    const found = this.resolveFixture(fid);
    if (!found) { this.stat.notFound++; this.stat.verifyFail++; return {ok: false, status: 'not_found', deduplicated: false}; }
    const maxAge = Number.isFinite(item.max_confirmed_age_sec) ? item.max_confirmed_age_sec : 15;
    // Požadované trhy musia patriť presne tomuto zápasu (`<fid>:mkt<extId>[:spec]`); cudzí identifikátor nie je dôkaz.
    const reqM = (Array.isArray(item.market_ids) ? item.market_ids : []).map(String);
    const prefix = found.id + ':';
    const wantM = reqM.filter(id => id.startsWith(prefix)).map(id => id.slice(prefix.length));
    const wantS = (Array.isArray(item.selection_ids) ? item.selection_ids : []).map(String);
    if (wantM.length !== reqM.length || (!wantM.length && wantS.length) || (wantM.length >= 2 && wantS.length)) {
      this.stat.verifyFail++;                          // cudzí trh, výber bez trhu alebo nejednoznačné zoskupenie
      return {ok: false, status: 'not_found', deduplicated: false};
    }
    // Gateway už vyhodnotil fresh_enough pred dispatchom; každý lístok z /api/ingest-verify preto vždy
    // vykoná čerstvý detail (started_at >= attemptAt), aby brána dostala dôkaz `confirmed_at >= started_at`.
    const key = 'detail:' + found.id;
    let own = null, joined = false, deduplicated = false;
    this.verifyWanted.set(found.id, (this.verifyWanted.get(found.id) || 0) + 1);
    try {
      for (let attempt = 0; attempt < 3; attempt++) {
        if (this.blocked()) { this.stat.verifyFail++; return {ok: false, status: 'source_unavailable', deduplicated}; }
        if (this.d.now() >= deadline) { this.stat.verifyFail++; return {ok: false, status: 'timeout', deduplicated}; }
        const busyNow = this.busy.has(key);
        const sub = this.submit(key, 'publish_verify', 1, async () => {
          if (this.d.now() >= deadline || this.blocked()) return null;
          return this.execDetail(found, {waitForReceipt: true});
        });
        if (sub) {
          deduplicated = sub.deduplicated;
          own = await sub.promise.catch(() => null);
          break;
        }
        if (!busyNow) break;
        deduplicated = true;
        // Zlúčenie so súbežnou úlohou: čaká sa na jej výsledok; termín ani zákaz sa neobchádzajú.
        const r = await new Promise(res => {
          const check = () => {
            if (this.blocked()) return res('off');
            if (this.d.now() >= deadline) return res('late');
            if (this.busy.has(key)) return void setTimeout(check, 50);
            res('done');
          };
          check();
        }).catch(() => 'none');
        if (r === 'off') { this.stat.verifyFail++; return {ok: false, status: 'source_unavailable', deduplicated: true}; }
        if (r === 'late') { this.stat.verifyFail++; return {ok: false, status: 'timeout', deduplicated: true}; }
        if (r !== 'done') break;
        const cur = this.fxIndex.get(found.id);
        if (cur && (cur.detailAt || 0) >= attemptAt && cur.detailReceipt) {
          joined = true;
          break;
        }
        // Ak pripojená požiadavka začala až od `attemptAt` a zlyhala (žiadny nový detailAt), neopakujeme ju agresívne.
        if (cur && (cur.detailStarted || 0) >= attemptAt && (cur.detailAt || 0) < attemptAt) {
          joined = true;
          break;
        }
        // Pripojená rozbehnutá požiadavka buď začala PRED `attemptAt` (jej confirmed_at = started_at < attemptAt
        // by u brány zlyhalo ako verify_proof_not_fresh), alebo odišla bez `waitForReceipt`: odošleme vlastný detail.
      }
    } finally {
      const left = (this.verifyWanted.get(found.id) || 1) - 1;
      if (left <= 0) this.verifyWanted.delete(found.id); else this.verifyWanted.set(found.id, left);
    }
    if (this.blocked()) { this.stat.verifyFail++; return {ok: false, status: 'source_unavailable', deduplicated}; }
    // Termín sa kontroluje pred úspechom: odpoveď dokončená po ňom nie je úspešná revalidácia.
    if (this.d.now() >= deadline) { this.stat.verifyFail++; return {ok: false, status: 'timeout', deduplicated}; }
    const entry = this.fxIndex.get(found.id);
    // Dôkaz sa stavia z objektu, ktorý sa PRÁVE vrátil: vlastnej odpovede (`at >= attemptAt`), alebo (pri zlúčení)
    // odpovede súbežnej úlohy začatej až od začiatku tohto pokusu a potvrdenej receiptom.
    const view = (own && own.at >= attemptAt && own.receiptConfirmed ? own : null)
      || (joined && entry && (entry.detailAt || 0) >= attemptAt && entry.detailReceipt ? {at: entry.detailAt, mk: entry.detailMk} : null);
    if (view && this.proof(view, wantM, wantS, this.d.now(), maxAge)) {
      this.stat.verifyOk++;
      this.lanes.verify++;
      return {ok: true, status: 'refreshed', confirmed_at: view.at, deduplicated};
    }
    this.stat.verifyFail++;
    return {ok: false, status: view ? 'not_found' : 'fetch_failed', deduplicated};
  }
  attachVerifyPoller(api) {
    this.verifyPoller = createVerifyPoller({
      api, site: 'stake', generation: this.d.generation,
      onVerify: async item => (await this.verifyFixture(item)).ok,
      isOff: () => this._stopped || !Number.isSafeInteger(this.d.generation) || this.d.generation < 0 || this.blocked(),
      now: () => this.d.now(),
    });
    return this.verifyPoller;
  }

  // --- plánovacia slučka ---
  pressure() {
    // Tlak na tempo: meškajúce ciele alebo splatná práca čaká vo fronte.
    return this.missedNow > 0 || !!(this.pool && this.pool.status().queued > 0);
  }
  workload() {
    const now = this.d.now(), overlap = overlapSnapshot(this.d.plan(), 'stake');
    let pending = 0, overdue = 0, fxOverdue = 0, required = 0;
    for (const [key, t] of this.tours) {
      pending++;
      const ev = this.evalTour(key, now, overlap);
      const goal = ev.goal;
      if (!t.passAt || now - t.passAt >= goal) overdue++;
      required += Math.max(1, t.pagesDone || 1) / Math.max(15, goal);
    }
    let soloExpired = 0, startedExpired = 0;
    for (const [id, fx] of this.fxIndex) {
      if (fx.at && now - fx.at < this.candidateTtlSec) continue;
      fxOverdue++;
      if (fx.start != null && fx.start <= now) startedExpired++;
      else if (!overlap.stale && !refreshPriority(overlap, id) && !(fx.slug && refreshPriority(overlap, fx.slug))) soloExpired++;
    }
    const rps = this.adaptive.effective();
    return {
      tours_pending: pending, tours_overdue: overdue, overdue, fx_known: this.fxIndex.size, fx_overdue: fxOverdue,
      started_expired: startedExpired,
      ...(!overlap.stale && {solo_expired: soloExpired, overlap_overdue: fxOverdue - soloExpired - startedExpired}),
      missed_targets: this.missedNow, required_rps: +required.toFixed(2),
      capacity_insufficient: required > rps * 1.2, effective_rps: +rps.toFixed(2),
      sweep_estimate_sec: rps > 0 ? Math.ceil([...this.tours.values()].reduce((n, t) => n + Math.max(1, t.pagesDone || 1), 0) / rps) : null,
      bg_share: this.lanes.scored + this.lanes.background ? +(this.lanes.background / (this.lanes.scored + this.lanes.background)).toFixed(3) : 0,
    };
  }
  prune() {
    // Katalóg zápasov: vyhadzujeme začaté staré a najstaršie nad strop – chráni pamäť, plánovanie je v tours.
    const now = this.d.now();
    for (const [id, fx] of this.fxIndex) {
      if ((fx.start !== null && fx.start < now - 6 * 3600) || (!this.tours.has(fx.key) && now - fx.at > 600)) {
        this.fxIndex.delete(id);
        const set = this.tourFx.get(fx.key);
        if (set) set.delete(id);
      }
    }
    while (this.fxIndex.size > FXINDEX_KEEP) {
      const id = this.fxIndex.keys().next().value;
      const fx = this.fxIndex.get(id);
      this.fxIndex.delete(id);
      if (fx) { const set = this.tourFx.get(fx.key); if (set) set.delete(id); }
    }
  }
  async schedule() {
    // Držíme v obraze len toľko práce, koľko workerov dokáže prekryť – ďalšie by vo fronte zastarávali.
    for (;;) {
      if (this.blocked() || this.uploadFull()) return;
      const pool = this.ensurePool();
      const st = pool.status();
      if (st.queued + st.active_workers >= this.poolSize + this.pagesAhead) return;
      const job = this.pickJob(this.d.now(), !st.queued && st.active_workers < this.poolSize);
      if (!job) return;
      if (job.kind === 'discovery') {
        this.submit('discovery', 'discovery', 5, () => this.discovery());
        continue;
      }
      if (job.kind === 'detail') {
        // Fast layer: cielený detail presne tejto udalosti (rovnaký rozpočet, dedup podľa `detail:<id>`).
        const found = this.fxIndex.get(job.id);
        if (found) this.submit('detail:' + job.id, 'refresh', 10, async () => {
          if (this.blocked()) return null;
          this.stat.fast++;
          const timing = {};
          const r = await this.execDetail({id: job.id, ...found}, {timing});
          // Pauza sa viaže na kanonický záznam katalógu: nepotvrdený detail (žiadne vlastné pozorovanie,
          // napr. zápas už je live) oddiali ďalší pokus; úspech pauzu zruší. Pri pauze/zákaze zdroja
          // (permit abort) nesmie detail falošne označiť zápas ako `fastFailAt`.
          const live = this.fxIndex.get(job.id);
          if (live) {
            if (r) delete live.fastFailAt;
            else if (!timing.unsent && !this.blocked() && !this.adaptive.paused()) live.fastFailAt = this.d.now();
          }
          return r;
        });
        continue;
      }
      const key = job.key;
      this.submit('pass:' + key, job.lane === 'refresh' ? 'refresh' : 'background', job.lane === 'spare' ? 30 : 20, async () => {
        if (this.blocked()) return false;
        const ok = await this.pass(key);
        if (ok && job.lane === 'spare' && this.tours.get(key)?.lastEnd === 'done') this.lanes.spare = (this.lanes.spare || 0) + 1;
        return ok;
      });
    }
  }
  state() {
    const n = this.d.now(), ago = t => t ? Math.round(n - t) : -1, s = this.stat;
    return {site: 'stake', tab: 'automat', born: ago(s.born), collect: true, rps: +this.rate.toFixed(2), hidden: false, leader: true, lock_other_age: -1,
      adaptive_rate: this.adaptive.snapshot(this.workload()),
      blocked_for: this.blocked() ? Math.max(0, Math.round(this.blockedUntil - n)) : 0, wanted: 0, hot: 0, hybrid: false, fill: 0,
      rounds: s.rounds, round_start: s.roundAt ? +(n - s.roundAt).toFixed(1) : -1,
      round_end: s.roundEnd ? +(n - s.roundEnd).toFixed(1) : -1, running: s.roundAt > s.roundEnd,
      round_sec: s.roundAt && s.roundEnd >= s.roundAt ? +(s.roundEnd - s.roundAt).toFixed(3) : null,
      ok: s.ok, fail: s.fail, timeout: s.timeout,
      requests: s.requests, discoveries: s.discoveries, disc_pages: s.disc_pages, passes: s.passes, passes_capped: s.passes_capped, pages: s.pages,
      fixtures: this.fxIndex.size, details: s.details, fast: s.fast, verify_ok: s.verifyOk, verify_fail: s.verifyFail, not_found: s.notFound,
      filtered_srl: s.filtered_srl, filtered_rows: s.filtered_rows, outright: s.outright,
      oversize: s.oversize, invalid: s.invalid, gql_errors: s.gql_errors,
      sports: this.sportList().length, tours: this.tours.size, gaps: [...this.gaps].sort(), lanes: {...this.lanes},
      probe: {at: this.probe.at || 0, ok: this.probe.ok},
      boosted: overlapSnapshot(this.d.plan && this.d.plan(), 'stake').boostSet.size,
      actual_rps: this.actualRps ?? null, resource_metrics: this.d.resources?.() ?? null,
      background_rps: this.d.networkPaced ? this.backgroundRps ?? null : this.adaptive.background ?? null,
      background_over_budget: this.d.networkPaced ? (this.backgroundRps == null ? null : this.backgroundRps >= this.rate) : this.backgroundOverBudget(),
      verify: !!this.verifyPoller,
      worker_pool: this.pool ? this.pool.status() : {active_workers: 0, worker_limit: this.workers(), queued: 0, deduplicated: 0, by_layer: {}},
      config_error: this.configError, freshness_mode: this.freshnessMode, candidate_ttl_sec: this.candidateTtlSec,
      last_ok: ago(s.lastOk), last_fail: ago(s.lastFail), last_status: s.lastStatus, tick: s.rounds, err: s.err || ''};
  }
  stop() {
    this._stopped = true;
    this._running = false;
    if (this._refillTimer) { clearImmediate(this._refillTimer); this._refillTimer = null; }
    if (this._verifyTimer) { clearInterval(this._verifyTimer); this._verifyTimer = null; }
    if (this.pool) this.pool.stop();
  }
  async run(stopped) {
    this._stopped = false;
    const isStopped = () => this._stopped || stopped();
    if (!this.verifyPoller) return this.runRounds(isStopped);
    // Nezávislý 1 s poller (vzor nike.mjs): verify lístky nečakajú za krokmi hlavnej slučky,
    // ale stále ich stráži rovnaký R17b generation-fenced verifyPoller aj stop/blocked brána.
    let verifyBusy = false;
    const poll = async () => {
      if (verifyBusy || isStopped() || this.blocked()) return;
      verifyBusy = true;
      try { await this.verifyPoller.pollOnce(); }
      catch (_) { /* nedostupná brána: lístok ostáva pod vlastným deadlinom */ }
      finally { verifyBusy = false; }
    };
    const timer = setInterval(poll, 1000);
    this._verifyTimer = timer;
    try {
      void poll();
      return await this.runRounds(isStopped);
    } finally {
      clearInterval(timer);
      if (this._verifyTimer === timer) this._verifyTimer = null;
    }
  }
  async runRounds(stopped) {
    let stateAt = 0;
    this._running = true;
    this._stopCheck = stopped;
    try {
      for (;;) {
        if (stopped()) {
          // STOP: žiadna ďalšia požiadavka ani upload – fronta sa zruší, rozbehnuté evalAsync zlyhá so zatvorenou kartou.
          if (this.pool) this.pool.stop();
          return 'stopped';
        }
        if (this.wrongHost >= 3 || this.pageFail >= 8) return 'page';
        const n = this.d.now();
        if (n - stateAt >= 20) { stateAt = n; try { await this.d.upload({url: STAKE_ORIGIN + '/__surebet_state', body: null, data: this.state()}); } catch (_) {} }
        const ran = !this.blocked();
        if (ran) {
          this.stat.roundAt = n;
          await this.schedule();
          if (n - this._lastPruneAt >= 10) {
            this._lastPruneAt = n;
            this.prune();
          }
          this.stat.rounds++;
        }
        await this.d.sleep(400);
        // Kolo = jedna obrátka slučky (rozvrh + čakanie), takže trvanie je skutočne zmerané, nie alias času požiadavky.
        if (ran) this.stat.roundEnd = this.d.now();
      }
    } finally {
      this._running = false;
      this._stopCheck = null;
      if (this._refillTimer) { clearImmediate(this._refillTimer); this._refillTimer = null; }
    }
  }
}
