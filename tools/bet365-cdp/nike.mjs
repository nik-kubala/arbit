// Samostatný zberač Niké (prematch) – rovnaké verejné dáta a rovnaký tvar odosielania ako rozšírenie (extension/inject.js),
// len ho neriadi stránka, ale tento program: každú požiadavku vykoná OTVORENÁ STRÁNKA nike.sk (fetch v jej kontexte),
// takže časovače nebrzdí uspatá karta a beží to aj bez rozšírenia (napr. na počítači, ktorý ide 24/7).
// Katalóg menu si zberač objaví z init-data/portal (ten istý verejný endpoint, ktorý si načítava web); bez neho platí
// záložný zoznam MENUS / `nike_menus` z config.json. Menu sa otáčajú v oknách, aby katalóg nenaťahoval kolo.
// Zásady: len čítanie ponuky, žiadne prihlásenie. Odmietnutie preberá trvalý zákaz brány.
// Bez siete a bez Chrome sa dá testovať (všetko okolie prichádza cez `d`).
import {gunzipSync} from 'node:zlib';
import {coopAttempt} from './browser-budget.mjs';
import {siteOff, looksHtml, createVerifyPoller} from './plan.mjs';
import {AdaptiveRate, restrictedStatus, retryAfter, statusOf} from './adaptive-rate.mjs';
import {createWorkerPool} from './pool.mjs';
import {classifyResponseStatus} from './blocked.mjs';
import {overlapFactor, overlapSnapshot, overlapTier, priorityScore, refreshPriority} from './overlap.mjs';
import {loadBookmakerConfig} from './bookmaker-config.mjs';
export const NIKE_ORIGIN = 'https://www.nike.sk';
export const NIKE_HOME = NIKE_ORIGIN + '/';
const KEEP = new Set(['Zápas', '1. polčas', '1.set', 'Stávka bez remízy', 'Počet gólov dom.', 'Počet gólov hos.', 'Počet gólov v zápase', 'Počet gólov 1.polčas',
  'Handicap', 'Obaja dajú gól', 'Víťaz zápasu', 'Víťaz zápasu do rozhodnutia', 'Počet gólov do rozhodnutia', 'Počet setov', 'Handicap sety', 'Počet bodov']);
const pick = (o, keys) => { const r = {}; for (const k of keys) if (o && o[k] !== undefined) r[k] = o[k]; return r; };

// Orezanie odpovede na to, čo server porovnáva (zhodné s inject.js; server oreže ešte raz).
export function trimNike(d) {
  if (!d || !Array.isArray(d.markets)) return d;
  const keep = new Set(d.markets.filter(m => m && typeof m.name === 'string' && KEEP.has(m.name.trim())).map(m => String(m.marketId)));
  const sportEvents = Array.isArray(d.sportEvents) ? d.sportEvents : [];
  const bets = Array.isArray(d.bets) ? d.bets : [];
  return {hasMoreBets: d.hasMoreBets, maxBoxOrder: d.maxBoxOrder,
    sportEvents: sportEvents.filter(e => e && typeof e === 'object').map(e => pick(e, ['sportEventId', 'participants', 'expiration', 'isLive', 'sportId', 'tournamentName'])),
    markets: d.markets.filter(m => m && keep.has(String(m.marketId))).map(m => pick(m, ['marketId', 'name'])),
    bets: bets.filter(b => b && keep.has(String(b.marketId))).map(b => pick(b, ['betId', 'marketId', 'sportEventId', 'header', 'selectionGrid']))};
}
export const PAGE_LIMIT = 100;      // archív nike.js:5,471: limit 100 prejde, >~100 = HTTP 400; 100 = polovica strán proti 50
export const MAX_PAGES = 40;        // strop strán jedného reťazca (archív nike.js:472); natívna vetva má 50
export const CATALOGUE_SEC = 600;   // katalóg menu (init-data) sa obnovuje raz za 10 min
export const listPath = (day, menu, order) =>
  `/api-gw/nikeone/v1/boxes/search/portal?date=${day}&limit=${PAGE_LIMIT}&live=false&menu=${menu}&minutes&order=${order}&prematch=true&results=false`;
export const listMultiPath = (menus, order, day = '') => {
  const list = Array.isArray(menus) ? menus : [menus];
  return `/api-gw/nikeone/v1/boxes/search/portal?date=${day}&limit=${PAGE_LIMIT}&live=false&${list.map(m => 'menu=' + m).join('&')}&minutes&order=${order}&prematch=true&results=false`;
};
export const cataloguePath = () => '/api-gw/nikeone/v1/init-data/portal?live=false&prematch=true&results=false';
export const detailPath = id => `/api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId=${encodeURIComponent(id)}`;
export const MENUS = ['%2Ffutbal', '%2Fhokej', '%2Ftenis', '%2Fbasketbal', '%2Fhadzana', '%2Fvolejbal', '%2Fstolny-tenis',
  '%2Fcounter-strike', '%2Fdota-2', '%2Fleague-of-legends', '%2Fcall-of-duty', '%2Fmobile-legends', '%2Frainbow-six'];
// Koreňové menu (športy) z katalógu stránky: tvar `menu.items[]` s `slug`/`sportId`/`items` (HAR 18. 11. 2026,
// natívna vetva `prematch.py`, `_nodes` + `leaf_slugs`). Vracia zakódované slugy, aké čaká `listPath`.
export function menuSlugs(body) {
  const out = [], seen = new Set();
  for (const it of Array.isArray(body && body.menu && body.menu.items) ? body.menu.items : []) {
    if (!it || typeof it !== 'object' || it.sportId === null || it.sportId === undefined) continue;
    const slug = typeof it.slug === 'string' ? it.slug.trim() : '';
    if (!/^\/[^/]+$/.test(slug) || seen.has(slug)) continue;
    seen.add(slug); out.push(encodeURIComponent(slug));
  }
  return out;
}
const ymd = d => d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
export function days(nowMs, hours) {
  const out = [], mid = new Date(nowMs); mid.setHours(0, 0, 0, 0);
  for (let k = 0; k < 8; k++) { const d = new Date(mid.getTime() + k * 86400e3); if (d.getTime() <= nowMs + hours * 3600e3) out.push(ymd(d)); }
  return out;
}
// Výraz pre stránku: jedna požiadavka GET na vlastnú adresu stránky (rovnaká, akú robí web pri prezeraní ponuky).
export const fetchExpression = path => `(async () => { try {
  if (!/(^|\\.)nike\\.sk$/.test(location.hostname)) return {s: -2, h: location.hostname};
  const r = await fetch(${JSON.stringify(path)}, {credentials: 'include', redirect: 'manual', signal: AbortSignal.timeout(20000)});
  if (r.type === 'opaqueredirect') return {s: 'redirect'};
  if (r.headers.get('cf-mitigated') === 'challenge') return {s: 'challenge', retry: r.headers.get('Retry-After')};
  if (!r.ok) return {s: r.status, retry: r.headers.get('Retry-After')};
  const t = await r.text();
  if (t.length > 6e6) return {s: -3};
  if (t.length >= 32768 && typeof CompressionStream === 'function') {
    try {
      const stream = new Blob([t]).stream().pipeThrough(new CompressionStream('gzip'));
      const bytes = new Uint8Array(await new Response(stream).arrayBuffer());
      if (bytes.length * 4 >= t.length * 3) return {s: 200, t};
      if (bytes.toBase64) return {s: 200, gzip: bytes.toBase64()};
      let binary = '';
      for (let i = 0; i < bytes.length; i += 32768)
        binary += String.fromCharCode(...bytes.subarray(i, i + 32768));
      return {s: 200, gzip: btoa(binary)};
    } catch { /* Ponechaj pôvodné telo bez opakovania fetch. */ }
  }
  return {s: 200, t};
} catch (e) { return {s: 0, e: String(e && e.name || e).slice(0, 40)}; } })()`;

// Plánovanie (zhodné s `cdp_source.py`): kurz platí `PRE_MAX_AGE` od capture, preto sa detail žiada,
// keď je cena v polovici platnosti (`REFRESH_SEC` = target z plánu brány). Prvý detail má zaručený
// podiel dávky a objavovanie strop strán na kolo, aby nové zápasy a dlhé reťazce nevytlačili obnovu cien.
export const PRE_MAX_AGE = 120;        // legacy základ platnosti kurzu po capture; unified_300s = 300 s z Wave 0 politiky
export const UNIFIED_MAX_AGE = 300;    // schválený jednotný PREMATCH kandidátsky TTL (Wave 0 freshness.py)
const REFRESH_SEC = PRE_MAX_AGE / 2;   // predvolený interval bez plánu brány
const RETRY_SEC = 5;                   // neúspešný pokus sa neopakuje skôr
const FIRST_SHARE = 1 / 3;             // prvý detail (starší plán): najviac tretina dávky na kolo
const EXPIRY_SEC = 2;                  // zápas, ktorý začne skôr, kurz nestihne byť použiteľný
const DISCOVERY_SHARE = 1 / 3;         // objavovanie: najviac tretina tempa na kolo
const PRIORITY_SHARE = 5;              // každá piata požiadavka pre pozadie, ďalšia pre nové zápasy
const MAX_DETAIL_WORKERS = 8;          // horný technický strop paralelných workerov (Little's Law nad RTT × rps)
const MULTI_MENU_GROUP_SIZE = 6;       // dynamická skupina malých (<=1 strana) kategórií v jednom bez-date reťazci
const DATE_FALLBACK_TTL_SEC = 1800;    // dočasný návrat na date= pri cap/chybe kategórie
const AUTHORITATIVE_DATE_EVERY = 10;   // každý N-tý prechod robí autoritatívny date-partitioned check
const INCOMPLETE_BASE_SEC = 60;        // exponenciálny odstup pre opakovane neúplné detaily (60..600 s)
const INCOMPLETE_MAX_SEC = 600;
const STALE_VETO_EXPIRE_SEC = 90;      // po 90 s bez potvrdenia bránou veto vyprší (zahodený upload / parse_error)
const HORIZON_GOALS = {lt_1h: 30, h1_6: 60, h6_24: 120, gt_24h: 180, unmatched_bg: 240};
// #102: brána odmietne prázdny detail ako `detail.empty_events` a nič si nezapamätá, takže riadok
// ostáva „missing“ a lane `first` ho skúšala v každom kole. Naozaj prázdny zápas preto dostane pevné
// okno iba v RAM generácie: ďalší pokus najviac raz za `EMPTY_PROBE_SEC`. Okno je kratšie než bežná
// obnova ceny, takže kurzy, ktoré sa medzitým objavia bez zmeny plánu, objaví najbližší pokus a nič
// sa nezahodí. Zmena riadka plánu, neprázdna odpoveď aj spätný skok hodín ho rušia (fail-open).
const EMPTY_PROBE_SEC = REFRESH_SEC / 2;   // 30 s: polovica bežnej obnovy ceny
const EMPTY_PROBE_IDS = 512;               // ohraničená pamäť: najviac 512 ID

// Len pre lokálnu snímku agenta. Do fronty ani do perzistentného stavu AdaptiveRate nič nepridávame.
const EMPTY_REASONS = new Set(['first', 'recheck', 'partial', 'refresh', 'hot', 'c4', 'legacy']);
function detailReason(row) {
  // Typ vybraného riadka plánu; refresh zahŕňa aj obnovu vo voľnom slote.
  if (row.keys !== null) return 'refresh';
  if (row.incompleteCount > 0) return 'partial';
  if (!row.prior && row.capture > 0) return 'recheck';
  return !row.prior && row.capture === 0 ? 'first' : 'unknown';
}

class EmptyDetails {
  #seen = new Map();
  #last = 0;
  #start;
  #current;
  #previous;

  constructor(born, generation) {
    this.generation = generation;
    this.#advance(born);
  }

  #advance(at) {
    if (!Number.isFinite(at) || !Number.isSafeInteger(Math.floor(at)) || at < this.#last) {
      this.#current = this.#previous = null;
      this.#seen.clear();
      return false;
    }
    this.#last = at;
    const start = Math.floor(at / 300) * 300;
    if (this.#current && this.#start === start) return true;
    this.#previous = this.#current && start === this.#start + 300 ? this.#current : null;
    this.#start = start;
    this.#seen.clear();
    this.#current = {
      partial_window: Number(!this.#previous && at !== start), total: 0, raw_empty: 0, trim_only: 0,
      with_bets: 0, with_markets: 0, with_boxes: 0, more_bets: 0,
      first: 0, recheck: 0, partial: 0, refresh: 0, hot: 0, c4: 0, legacy: 0, unknown: 0,
      distinct: 0, repeat: 0, untracked: 0, overflow: 0,
      gap_lt10s: 0, gap_10_59s: 0, gap_60_89s: 0, gap_ge90s: 0, later_single_match: 0,
    };
    return true;
  }

  observe(at, id, reason, raw, out) {
    if (!this.#advance(at)) return;
    const s = this.#current;
    if (out.sportEvents.length) {
      // Iba návrat jednej zhodnej hlavičky. Bulk nemá ACK jednotlivých detailov.
      if (!this.#seen.size || raw.sportEvents.length !== 1) return;
      const prev = this.#seen.get(id), eid = raw.sportEvents[0]?.sportEventId;
      if (prev && !prev.matched && at > prev.at &&
          (eid === id || (Number.isSafeInteger(eid) && String(eid) === id))) {
        prev.matched = true;
        s.later_single_match++;
      }
      return;
    }
    s.total++;
    if (raw.sportEvents.length) s.trim_only++; else s.raw_empty++;
    if (raw.bets.length) s.with_bets++;
    if (raw.markets.length) s.with_markets++;
    if (Array.isArray(raw.boxes) && raw.boxes.length) s.with_boxes++;
    if (raw.hasMoreBets === true) s.more_bets++;
    s[EMPTY_REASONS.has(reason) ? reason : 'unknown']++;
    if (typeof id !== 'string' || !/^[0-9]{1,32}$/.test(id)) { s.untracked++; return; }
    const prev = this.#seen.get(id);
    if (!prev) {
      if (this.#seen.size >= 2048) { s.overflow++; return; }
      this.#seen.set(id, {at, matched: false});
      s.distinct++;
      return;
    }
    const gap = at - prev.at;
    prev.at = at;
    s.repeat++;
    s[gap < 10 ? 'gap_lt10s' : gap < 60 ? 'gap_10_59s' : gap < 90 ? 'gap_60_89s' : 'gap_ge90s']++;
  }

  snapshot(at) {
    if (!this.#advance(at)) return null;
    return {current: {...this.#current}, previous: this.#previous && {...this.#previous}};
  }
}

// #102: okno jedného zápasu, ktorý naozaj vrátil prázdny detail. `sig` je podpis stavu/overview
// riadka plánu v čase prázdnej odpovede – jeho zmena okno ruší, takže nové dôkazy zo zoznamu ani
// potvrdenie z detailu nečakajú. Hot lane a C4 overenie okno obchádzajú.
class EmptyCooldowns {
  #map = new Map();

  record(id, sig, at) {
    if (typeof id !== 'string' || !Number.isFinite(at)) return 0;
    this.#map.delete(id);                      // poradie v mape = najstarší prvý (prune)
    this.#map.set(id, {until: at + EMPTY_PROBE_SEC, at, sig});
    for (const [key, e] of this.#map) if (at - e.at >= EMPTY_PROBE_SEC) this.#map.delete(key);
    while (this.#map.size > EMPTY_PROBE_IDS) this.#map.delete(this.#map.keys().next().value);
    return EMPTY_PROBE_SEC;
  }

  // Nejasný čas (NaN, spätný skok hodín) okno ruší, aby sa blok nepredĺžil: fail-open, nový pokus.
  blocks(id, sig, at) {
    const e = this.#map.get(id);
    if (!e) return false;
    if (!Number.isFinite(at) || at < e.at || at - e.at >= EMPTY_PROBE_SEC || e.sig !== sig) {
      this.#map.delete(id);
      return false;
    }
    return true;
  }

  clear(id) { this.#map.delete(id); }

  snapshot(at) {
    let active = 0;
    for (const e of this.#map.values()) if (Number.isFinite(at) && at >= e.at && at - e.at < EMPTY_PROBE_SEC) active++;
    return {active, tracked: this.#map.size, probe_sec: EMPTY_PROBE_SEC};
  }
}

export class NikeCollector {
  #emptyDetails;
  #emptyCooldowns;
  emptyDetailSnapshot(at, generation) {
    if (!this.#emptyDetails || this.disposed || generation !== this.d.generation ||
        generation !== this.#emptyDetails.generation) return null;
    return this.#emptyDetails.snapshot(at);
  }
  // Čo sa líši medzi stávkovkami (fortuna.mjs tieto časti prepisuje):
  get site() { return 'nike'; }
  get label() { return 'Niké'; }
  get origin() { return NIKE_ORIGIN; }
  expr(path) { return fetchExpression(path); }
  full(path) { return NIKE_ORIGIN + path; }
  trim(path, data) { return trimNike(data); }
  detailPath(id) { return detailPath(id); }
  body(path) { return null; }            // telo požiadavky v odoslanom zázname (DOXXbet: POST)
  get maxRps() { return this.site === 'nike' ? 20 : 10; } // Wave 0 source_budgets.json: Niké technical_max_rps = 20 (nie povolenie!)
  get minCap() { return 1; }
  get rateKey() { return this.site; }
  get hotSec() { return 6; }
  get batch() { return 60; }                          // najviac detailov za jedno kolo
  opts(c) {
    return {rps: c.nike_rps, roundSec: c.nike_round_sec, hours: c.nike_hours, tech: c.nike_technical_max_rps,
      workers: c.nike_workers, listMode: c.nike_list_mode, listIntervalSec: c.nike_list_interval_sec,
      freshnessMode: c.freshness_mode, candidateTtlSec: c.candidate_ttl_sec,
      authEvery: c.nike_authoritative_every, bookmakersConfig: c.bookmakers_config, bookmakersCentral: c.bookmakers_central};
  }
  // d: {evalAsync(expr) -> objekt CDP alebo text podtriedy, upload(item), now() s, sleep(ms), plan(), say(...), cfg, load(), save(obj), api?}
  constructor(d) {
    this.d = d;
    const c = this.opts(d.cfg || {});
    let central = null;
    if (this.site === 'nike') {
      // `bookmakers_central` = už vyhodnotená efektívna položka z main.mjs (žiadny druhý load súboru);
      // `bookmakers_config` cesta ostáva spätná kompatibilita pre priame spustenie.
      if (c.bookmakersCentral && typeof c.bookmakersCentral === 'object') central = c.bookmakersCentral;
      else if (c.bookmakersConfig) {
        try {
          const loaded = loadBookmakerConfig({configPath: c.bookmakersConfig, legacyCfg: d.cfg || {}});
          central = loaded.bookmakers?.nike || null;
        } catch (_) { central = null; }
      }
    }
    const cfgnum = (v, fallback) => v === null || v === undefined || !Number.isFinite(Number(v)) ? fallback : Number(v);
    const legacy = this.site === 'nike'
      ? cfgnum(c.rps, central?.effective_ceiling_rps ?? 1)
      : Math.min(this.maxRps, Math.max(0.2, Number(c.rps) || 1));
    const technical = central
      ? Math.min(this.maxRps, Math.max(0, cfgnum(central.technical_max_rps, this.maxRps)))
      : Math.min(this.maxRps, Math.max(0, cfgnum(c.tech, this.maxRps)));
    // Centrálny režim: tempo je pravdivé (margin 1.0 pri 20/s = 20 požiadaviek/s); explicitný margin má prednosť.
    // Legacy režim bez centrály zachováva pôvodnú 1,1× rezervu.
    const margin = Math.max(1.0, cfgnum(cfgnum(central?.margin, NaN), cfgnum(d.cfg?.nike_margin, central ? 1.0 : 1.1)));
    // Centrálna konfigurácia je autoritatívna: legacy cfg kľúče tempa (nike_initial_rps/nike_hard_max_rps/…)
    // platia len bez centrály. Adaptívny strop štartuje na effektívnom strope (nie initial), učenie tak môže
    // narásť až na schválený obal a persistovaný strop regulátora nie je skryto orezaný.
    const rateKey = (key) => cfgnum(d.cfg?.[key], NaN);
    const nikeRateOpts = this.site === 'nike' ? {
      nike_initial_rps: central ? cfgnum(central.initial_rps, NaN) : rateKey('nike_initial_rps'),
      nike_hard_max_rps: central ? cfgnum(central.effective_ceiling_rps, NaN) : rateKey('nike_hard_max_rps'),
      nike_adaptive_ceiling_rps: central ? cfgnum(central.effective_ceiling_rps, NaN) : rateKey('nike_adaptive_ceiling_rps'),
      // R20: centrálny režim ignoruje zastarané `prematch.json` (`nike_rate_window_sec: 900`), aby
      // regulátor neostal zaseknutý pod stropom 20/s; zdieľané kľúče AdaptiveRate (180 s / 1 okno / +20 % / +1.0).
      nike_rate_window_sec: central ? cfgnum(central.adaptive_window_sec ?? central.window_sec ?? central.adaptive_rate?.window_sec, 180) : cfgnum(d.cfg?.nike_rate_window_sec, 180),
      nike_ramp_windows: central ? cfgnum(central.ramp_windows ?? central.adaptive_rate?.ramp_windows, 1) : cfgnum(d.cfg?.nike_ramp_windows, 1),
      nike_ramp_factor: central ? cfgnum(central.ramp_factor ?? central.adaptive_rate?.ramp_factor, 1.20) : cfgnum(d.cfg?.nike_ramp_factor, 1.20),
      nike_ramp_add: central ? cfgnum(central.ramp_add ?? central.adaptive_rate?.ramp_add, 1.0) : cfgnum(d.cfg?.nike_ramp_add, 1.0),
    } : {};
    this.adaptive = new AdaptiveRate(
      {...d, cfg: {...(d.cfg || {}), ...nikeRateOpts}},
      this.rateKey, legacy, margin, technical, false, this.minCap);
    if (d.networkPaced) this.networkPaced = true;   // echo pre main.mjs: kolektor networkPaced reálne implementuje
    this.roundSec = Math.max(5, Number(c.roundSec) || 10);
    this.hours = Math.min(168, Math.max(6, Number(c.hours) || 32));

    this.freshnessMode = c.freshnessMode || (central?.freshness_mode) || 'legacy';
    const ttlOverride = cfgnum(c.candidateTtlSec, NaN);
    this.candidateTtlSec = Number.isFinite(ttlOverride) && ttlOverride > 0
      ? ttlOverride
      : (this.freshnessMode === 'unified_300s' ? UNIFIED_MAX_AGE : PRE_MAX_AGE);
    this.configuredWorkers = cfgnum(c.workers ?? central?.workers, NaN);
    this.listMode = this.site === 'nike' ? (c.listMode || 'optimized') : 'date';
    this.listIntervalSec = this.site === 'nike'
      ? Math.max(this.roundSec, cfgnum(c.listIntervalSec, this.listMode === 'optimized' ? 60 : this.roundSec))
      : this.roundSec;
    this.authoritativeEvery = Math.max(0, Math.floor(cfgnum(c.authEvery, AUTHORITATIVE_DATE_EVERY)));
    const st = (d.load && d.load()) || {};
    this.blockedUntil = Number(st.blockedUntil) || 0;
    this.lastDetail = new Map(); this.attempt = new Map(); this.pending = new Map(); this.listAt = 0;
    this.menus = this.fallbackMenus; this.menuAt = 0; this.menuCursor = 0;
    // Dynamické učenie objemu kategórií (žiadny hardcoded zoznam športov) a fail-closed date fallback.
    this.menuPages = new Map();
    this.dateFallbackUntil = new Map();
    this.passCount = 0;
    this.ewmaRtt = 0.25;
    this.rttSamples = [];
    this.workerPool = null;
    this.workerPoolSize = 0;
    this.listsPromise = null;
    this._stopping = false;
    this._stopped = null;
    this.verifyPoller = d.api && this.site === 'nike' ? this.attachVerifyPoller(d.api) : null;
    this.stat = {ok: 0, fail: 0, timeout: 0, requests: 0, lastOk: 0, lastFail: 0, lastStatus: 0, rounds: 0, roundAt: 0, roundEnd: 0, born: d.now(), err: '',
      lists: 0, details: 0, events: 0, ends: {}, cut: 0, singleSkipped: 0, incompleteRetries: 0, verifyOk: 0, verifyFail: 0, missedDeadlines: 0,
      staleKeysVetoes: 0, recheckAborts: 0, inflightSkips: 0, emptyCooldowns: 0, emptyCooldownSkips: 0};
    if (this.site === 'nike') {
      if (Number.isSafeInteger(d.generation) && d.generation > 0) {
        this.#emptyDetails = new EmptyDetails(this.stat.born, d.generation);
      }
      this.#emptyCooldowns = new EmptyCooldowns();
      this.inflightDetails = new Set();   // čakajúci detail nesmie spotrebovať druhý slot
      this.verifyWanted = new Map();      // ID -> počet aktívnych C4 verify požiadaviek čakajúcich na receipt
    }
    this.lanes = {fair: 0, first: 0, useful: 0, incomplete: 0};
    this.turn = 0;
    this.wrongHost = 0;
  }
  get fallbackMenus() {       // záložný zoznam menu: `nike_menus` z config.json, inak archívny zoznam
    const m = this.d.cfg && this.d.cfg.nike_menus;
    return Array.isArray(m) && m.length ? m.map(s => encodeURIComponent(String(s))) : MENUS;
  }
  get rate() { return this.adaptive.current; }
  get cap() { return this.rate; }
  get K() { return Math.max(1, Math.min(10, Math.ceil(this.rate))); }
  // Pre Niké je počet nakonfigurovaných workerov strop, nie minimálny počet čakajúcich požiadaviek.
  workerCap() {
    if (Number.isFinite(this.configuredWorkers) && this.configuredWorkers >= 1) {
      return Math.max(1, Math.min(MAX_DETAIL_WORKERS, Math.floor(this.configuredWorkers)));
    }
    return MAX_DETAIL_WORKERS;
  }
  detailWorkers() {
    const cap = this.workerCap();
    if (this.site !== 'nike' && Number.isFinite(this.configuredWorkers) && this.configuredWorkers >= 1) return cap;
    const rate = this.paceRate();
    if (!Number.isFinite(rate) || rate <= 0) return 1;
    // Nakonfigurovaný strop nesmie byť priškrtený na 2 čisto HTTP ewmaRtt Littleho zákonom (CDP evaluate,
    // kompresia a fronta pridávajú réžiu mimo sieťového RTT). Pri nízkom tempe (<1 req/s) ostáva 1 worker,
    // pri vyššom tempe sa povolí až workerCap() súbežných workerov pod jedným AdaptiveRate / sieťovým permitom.
    const rtt = Math.max(0.15, Math.min(0.6, this.ewmaRtt || 0.25));
    return Math.max(1, Math.min(cap, Math.ceil(Math.max(rate, rate * rtt * 1.5))));
  }
  ensurePool() {
    // Niké mení počet aktívnych slučiek, nie pool: výmena by rozdelila deduplikáciu s publish_verify.
    const target = this.site === 'nike' ? this.workerCap() : this.detailWorkers();
    if (!this.workerPool || target !== this.workerPoolSize) {
      this.workerPoolSize = target;
      // Pacing ostáva jediné miesto v this.get() -> adaptive.pace(); pool nesmie zdvojiť čakanie.
      this.workerPool = createWorkerPool({maxWorkers: this.workerPoolSize, pace: async () => true, maxQueue: 256, now: () => this.d.now()});
    }
    return this.workerPool;
  }
  recordRtt(sec) {
    if (!Number.isFinite(sec) || sec < 0) return;
    this.ewmaRtt = this.ewmaRtt * 0.8 + sec * 0.2;
    this.rttSamples.push(sec);
    if (this.rttSamples.length > 200) this.rttSamples.shift();
  }
  rttPercentilesMs() {
    if (!this.rttSamples.length) return {p50: 0, p90: 0, p95: 0, p99: 0};
    const s = this.rttSamples.slice().sort((a, b) => a - b);
    const q = p => Math.round(s[Math.min(s.length - 1, Math.floor(p * (s.length - 1)))] * 1000);
    return {p50: q(0.50), p90: q(0.90), p95: q(0.95), p99: q(0.99)};
  }
  blocked() { return this.adaptive.paused() || this.d.now() < this.blockedUntil || siteOff(this.d, this.site); }
  halted() { return Boolean(this.disposed || this._stopping || this._stopped?.()); }
  // Pozadie vlastnej stránky čerpá ten istý rozpočet: main.mjs ho volá z traffic flush.
  observeBackground(rps) { if (this.adaptive.setBackground) this.adaptive.setBackground(rps); }
  get collectAll() { return !!(this.d.cfg && this.d.cfg.collect_all === true); }      // collect_all: posielať surové odpovede
  isRefresh(path) { return path.includes('/extended/'); }
  validResponse(path, data) {
    if (path.includes('/init-data/')) return Array.isArray(data?.menu?.items);
    // poľa markets sa nezahodí – ceny v nej zostávajú použiteľné a koniec posudzuje brána.
    if (path.includes('/boxes/search/')) return Array.isArray(data?.sportEvents) && Array.isArray(data?.bets);
    return Array.isArray(data?.sportEvents) && Array.isArray(data?.markets) && Array.isArray(data?.bets);
  }
  async restrict(startedAt, kind, status, retry) {
    const now = this.d.now(), until = now + Math.max(1800, retry);
    if (now < this.blockedUntil) {
      if (retry && until > this.blockedUntil) {
        this.blockedUntil = until;
        this.d.save?.({blockedUntil: until});
      }
      return;                       // neprepísať dôvod zákazu ani znova neznížiť tempo
    }
    this.blockedUntil = until;
    this.adaptive.restrict(startedAt, kind, Math.max(this.minCap, this.rate * 0.75), this.blockedUntil);
    await this.d.upload({url: this.origin + '/__surebet_blocked', body: null, data: {status, until: this.blockedUntil * 1000}});
    this.d.say?.(`${this.label}: ${status === 'challenge' ? 'overenie' : 'HTTP ' + status} – zber zastavený.`);
  }
  async get(path, note, stillEligible, opts) {
    // networkPaced: povolenie vystavuje sieťová vrstva automatu (jediný pace bod vrátane pozadia stránky);
    // vlastné čakanie sa preskočí, learning pre vlastné požiadavky ostáva v observe().
    const kind = this.isRefresh(path) ? 'refresh' : 'discovery';
    if (!this.d.networkPaced && !await this.adaptive.pace(() => this.blocked() || (kind === 'discovery' && this.halted()))) return null;
    if (this.blocked() || (stillEligible && !stillEligible())) return null;
    const startedAt = this.d.now();
    const attempt = coopAttempt(this);
    const unsent = () => {
      if (this.site === 'nike' && opts) opts.unsent = true;
      return null;
    };
    const observe = (outcome, retry = 0) => this.adaptive.observe(startedAt, outcome, kind, outcome === 'ok' && (this.pressure?.() ?? false), retry);
    let r;
    try {
      // Runtime.evaluate už používa returnByValue. Podtriedy s vlastným výrazom vracajú text.
      const value = await this.d.evalAsync(this.expr(path));
      r = typeof value === 'string' ? JSON.parse(value) : value;
      if (!r || r.s == null) throw new Error('Chýba stav odpovede CDP');
      // Limit 6 miliónov jednotiek UTF-16 aj pre znaky s trojbajtovým UTF-8.
      if (r.s === 200 && r.gzip && this.site === 'nike') {
        r.t = gunzipSync(Buffer.from(r.gzip, 'base64'), {maxOutputLength: 18e6}).toString();
        if (r.t.length > 6e6) throw new Error('Príliš veľká odpoveď CDP');
      }
    } catch (e) {
      if (attempt?.unsent) return unsent();
      if (this.site === 'nike' && this.adaptive.paused()) return null;  // zastavený permit nie je strata karty
      if (e?.code !== 'CDP_NOT_SENT') observe('transient');
      this.stat.timeout++; this.stat.lastFail = this.d.now(); this.stat.lastStatus = -1;
      this.pageFail = (this.pageFail || 0) + 1; return null;
    } finally { attempt?.close(); }
    if (r.s === 0 && attempt?.unsent) return unsent();
    this.stat.lastStatus = r.s;
    const rtt = Math.max(0, this.d.now() - startedAt);
    if (r.s === -2) { this.wrongHost++; return null; }
    if (r.s === 0 && this.site === 'nike' && this.adaptive.paused()) return null;
    this.stat.requests++;             // požiadavka skutočne odišla zo stránky (network-admitted, split telemetria)
    const retry = retryAfter(r.retry, this.d.now());
    const cls = classifyResponseStatus(r.s, r.t);
    if (r.s === 'redirect' || restrictedStatus(r.s) || (cls.blocked && r.s !== 200)) { await this.restrict(startedAt, kind, r.s, retry); return null; }
    if (r.s !== 200) { observe(statusOf(r.s), retry); this.stat.fail++; this.stat.lastFail = this.d.now(); if (r.s === 0) this.pageFail = (this.pageFail || 0) + 1; return null; }
    let data;
    try { data = JSON.parse(r.t); }
    catch (_) {
      if (cls.blocked || looksHtml(r.t)) await this.restrict(startedAt, kind, 'challenge', 0);
      else observe('invalid');
      this.stat.fail++; return null;
    }
    if (this.blocked()) return null;       // ďalšia rozbehnutá odpoveď nesmie po zákaze nahrať dáta
    if (!this.validResponse(path, data)) { observe('invalid'); this.stat.fail++; return null; }
    observe('ok');
    // networkPaced (CDP): RTT kŕmi výhradne transportný pozorovateľ na meranej odpovedi (bez queue wait);
    // wall stena obsahuje čakanie rozpočtu a do Littleho zákona sa nikdy nemieša. Legacy si wall necháva.
    if (!this.d.networkPaced) this.recordRtt(rtt);
    const capturedAt = this.d.now();
    this.stat.ok++; this.stat.lastOk = this.d.now(); this.pageFail = 0;
    const out = this.collectAll ? data : this.trim(path, data);
    if (this.#emptyDetails && kind === 'refresh' && !this.disposed && this.#emptyDetails.generation === this.d.generation) {
      this.#emptyDetails.observe(capturedAt, opts?.fixtureId, opts?.reason, data, out);
    }
    // #102: okno drží iba naozaj prázdny detail (`raw_empty`); akýkoľvek obsah alebo iný tvar ho ruší.
    // Nové kurzy preto objaví najbližší pokus (najviac EMPTY_PROBE_SEC), nič sa nezahadzuje.
    if (this.#emptyCooldowns && kind === 'refresh' && opts?.fixtureId != null) {
      const id = String(opts.fixtureId);
      if (data.sportEvents.length || out.sportEvents.length) this.#emptyCooldowns.clear(id);
      else if (opts.emptySig != null) {
        this.#emptyCooldowns.record(id, opts.emptySig, capturedAt);
        this.stat.emptyCooldowns++;
      }
    }
    // `note(out)` = diagnostické značky pre bránu (pass/strana/počet reťazcov/koniec); do požiadavky nejdú
    const needReceipt = this.site === 'nike' && kind === 'refresh'
      && (opts?.waitForReceipt === true || (opts?.fixtureId != null && (this.verifyWanted?.get(String(opts.fixtureId)) || 0) > 0));
    const payload = {url: this.full(path) + (note ? note(out) : ''), body: this.body(path), data: out, captured_at: capturedAt};
    const delivered = needReceipt
      ? await this.d.upload(payload, {waitForReceipt: true})
      : await this.d.upload(payload);
    if (this.site === 'nike' && kind === 'refresh') {
      if (needReceipt) {
        if (delivered !== true) return null;
        this.receiptConfirmed ??= new WeakSet();
        this.receiptConfirmed.add(out);
      } else if (delivered === false) {
        return null;
      }
      this.captureTimes ??= new WeakMap();
      this.captureTimes.set(out, capturedAt);
    }
    return out;
  }
  async pool(items, fn, k) {
    const q = items.slice();
    const worker = async () => { while (q.length) { const it = q.shift(); try { await fn(it); } catch (_) {} } };
    await Promise.all(Array.from({length: Math.max(1, Math.min(k, q.length))}, worker));
  }
  // Katalóg menu: vlastný zoznam stránky (init-data/portal, verejný endpoint, ktorý web sám načítava),
  // inak záložný zoznam (`nike_menus` z konfigurácie alebo archívny MENUS). Odpoveď ide do brány, aby
  // cdp_source vedel porovnať deklarované menu so zozbieranými.
  async catalogue() {
    const n = this.d.now();
    if (this.menuAt && n - this.menuAt < CATALOGUE_SEC) return this.menus;
    if (this.halted()) return [];
    const request = {};
    const found = menuSlugs(await this.get(cataloguePath(), undefined, () => !this.halted(), request));
    if (request.unsent) { this.listAt = 0; return []; }
    if (this.halted()) return [];
    this.menuAt = n;
    if (found.length) this.menus = found;                    // chyba/starší katalóg: ostáva posledný známy
    return this.menus;
  }
  // Dôvod konca reťazca: 'done' = doslovné hasMoreBets=false, 'invalid' = hasMoreBets nie je boolean,
  // 'no-cursor' = kurzor chýba alebo nie je celé číslo, 'repeat' = zopakovaný kurzor (rovnaký alebo
  // návrat k staršiemu, čím sa zachytí zacyklenie), 'cap' = strop strán. Autoritu rádov (konzistenciu
  // sportEvents/bets/boxes) posudzuje brána – zberač rozhoduje len podľa booleanu a kurzora. Natívne
  // dôkazy (HAR 18. 11. 2026, E84–E204): hasMoreBets je vždy boolean, maxBoxOrder je celé číslo rovné
  // orderu posledného boxu a poradia boxov v stránke rastú; monotónnosť medzi stranami dokázaná nie je,
  // preto zatiaľ nevidený menší kurzor pokračuje a končí až jeho zopakovanie.
  step(d, chain) {
    if (!d || typeof d !== 'object') return 'invalid';
    if (d.hasMoreBets === false) return 'done';
    if (d.hasMoreBets !== true) return 'invalid';
    const next = d.maxBoxOrder;
    if (!Number.isSafeInteger(next)) return 'no-cursor';
    if (chain.seen.has(next)) return 'repeat';
    return chain.page + 1 >= MAX_PAGES ? 'cap' : 'more';
  }
  // Tempo, ktorým sa naozaj ide: adaptívny regulátor (ak je zapojený), inak starý strop.
  paceRate() { return this.adaptive && Number.isFinite(this.adaptive.current) ? this.adaptive.current : this.rate; }
  // Strop strán objavovania na kolo: zvyšok tempa patrí obnove detailov, inak dlhý reťazec vytlačí
  // čerstvosť cien. Prechod sa smie rozdeliť medzi kolá – `pass` a `pass_started_at` sa nemenia.
  discoveryBudget() { return Math.max(1, Math.round(this.paceRate() * this.roundSec * DISCOVERY_SHARE)); }
  // Reťazec = jedna dvojica deň × menu; strany idú po rade. Každá strana nesie `pass`, `pass_started_at`
  // (začiatok prechodu v jednotkách captured_at), `page` a `chains` (koľko reťazcov prechod má), posledná
  // aj `end` – bez `end` je reťazec nedokončený a brána z neho nemaže.
  newPass(menus) {
    this.passCount++;
    const now = this.d.now();
    const useAuthoritativeDate = this.listMode === 'date'
      || (this.authoritativeEvery > 0 && this.passCount > 1 && this.passCount % this.authoritativeEvery === 0);
    const chains = [];
    if (useAuthoritativeDate) {
      const window = [], take = this.listMode === 'date'
        ? Math.min(menus.length, Math.max(1, Math.ceil(this.paceRate())))
        : menus.length;
      for (let i = 0; i < take; i++) window.push(menus[(this.menuCursor + i) % menus.length]);
      if (this.listMode === 'date') this.menuCursor = (this.menuCursor + take) % menus.length;
      for (const day of days(now * 1000, this.hours)) {
        for (const menu of window) chains.push({day, menus: [menu], menu, order: '', page: 0, seen: new Set(), mode: 'date'});
      }
    } else {
      // Optimized bez-date + dynamické zlučovanie malých (<=1 strana) kategórií. Žiadny hardcoded zoznam športov.
      const dateDays = days(now * 1000, this.hours);
      const small = [];
      for (const menu of menus) {
        const fbUntil = this.dateFallbackUntil.get(menu) || 0;
        if (fbUntil > now) {
          for (const day of dateDays) chains.push({day, menus: [menu], menu, order: '', page: 0, seen: new Set(), mode: 'date_fallback'});
          continue;
        }
        const prevPages = this.menuPages.get(menu);
        if (prevPages !== undefined && prevPages <= 1) {
          small.push(menu);
        } else {
          chains.push({day: '', menus: [menu], menu, order: '', page: 0, seen: new Set(), mode: 'nodate'});
        }
      }
      for (let i = 0; i < small.length; i += MULTI_MENU_GROUP_SIZE) {
        const group = small.slice(i, i + MULTI_MENU_GROUP_SIZE);
        chains.push({day: '', menus: group, menu: group[0], order: '', page: 0, seen: new Set(), mode: group.length > 1 ? 'multi' : 'nodate'});
      }
    }
    return {id: String(Math.round(now * 1000)), started: now, total: chains.length, chains, cursor: 0, pages: 0,
      mode: useAuthoritativeDate ? 'date' : 'optimized'};
  }
  async page(chain, pass) {
    let end = 'more';
    const request = {};
    const reqPath = chain.menus && chain.menus.length > 1
      ? listMultiPath(chain.menus, chain.order, chain.day)
      : listPath(chain.day, chain.menu, chain.order);
    const scopeTag = chain.day === '' ? '&scope=all' : '';
    const d = await this.get(reqPath, out => {
      end = this.step(out, chain);
      return `${scopeTag}&pass=${pass.id}&pass_started_at=${pass.started}&page=${chain.page}&chains=${pass.total}` + (end === 'more' ? '' : '&end=' + end);
    }, () => !this.halted(), request);
    if (!d) {
      // Bez odoslania sa kurzor neposunie a menu neprejde do náhradného režimu.
      if (request.unsent) { this.listAt = 0; return 'stopped'; }
      if (this.halted()) return 'stopped';
      this.stat.cut++;
      if (chain.day === '') for (const m of chain.menus || [chain.menu]) this.dateFallbackUntil.set(m, this.d.now() + DATE_FALLBACK_TTL_SEC);
      return 'cut';
    }
    this.stat.lists++;
    pass.pages++;
    this.stat.events += Array.isArray(d.sportEvents) ? d.sportEvents.length : 0;
    if (end !== 'more') {
      this.stat.ends[end] = (this.stat.ends[end] || 0) + 1;
      const totalPages = chain.page + 1;
      if (end === 'done') {
        for (const m of chain.menus || [chain.menu]) {
          // Pri multi-menu udržíme nízky objem len ak celá skupina bola <= 2 strany; inak ju v ďalšom kole rozdelíme.
          this.menuPages.set(m, chain.menus && chain.menus.length > 1 ? (totalPages <= 2 ? 1 : totalPages) : totalPages);
        }
      } else if (chain.day === '') {
        // Ak bez-date alebo multi-menu narazí na cap/repeat/no-cursor/invalid, kategória bezpečne spadne na date=.
        for (const m of chain.menus || [chain.menu]) {
          this.menuPages.set(m, MAX_PAGES);
          this.dateFallbackUntil.set(m, this.d.now() + DATE_FALLBACK_TTL_SEC);
        }
      }
      return end;
    }
    chain.seen.add(Number(d.maxBoxOrder));
    chain.order = String(d.maxBoxOrder);
    chain.page++;
    return 'more';
  }
  async lists() {
    let budget = this.discoveryBudget();
    if (this.halted() || this.blocked()) return;
    if (!this.pass) {
      const menus = await this.catalogue();
      if (!menus.length || this.halted() || this.blocked()) return;
      this.pass = this.newPass(menus);
      this.stat.events = 0;
    }
    const pass = this.pass;
    while (budget-- > 0 && pass.cursor < pass.chains.length && !this.blocked() && !this.halted() && !this.uploadFull()) {
      const res = await this.page(pass.chains[pass.cursor], pass);
      if (res === 'stopped') return;
      if (res !== 'more') pass.cursor++;
    }
    if (pass.cursor >= pass.chains.length) this.pass = null;
  }
  due(id, sec, n = this.d.now()) {
    return !this.pending.has(id) && n - (this.lastDetail.get(id) || 0) >= sec && n - (this.attempt.get(id) || 0) >= RETRY_SEC;
  }
  detail(id, stillEligible, opts) {
    id = String(id);
    if (this.pending.has(id)) return this.pending.get(id);
    const previous = this.attempt.get(id);
    const request = {fixtureId: id, waitForReceipt: Boolean(opts?.waitForReceipt),
      reason: opts?.waitForReceipt ? 'c4' : opts?.reason,
      // C4 overenie (deadline, receipt) nemení plánovanie: odstup prázdnych detailov sa ho netýka.
      emptySig: opts?.waitForReceipt ? null : (opts?.emptySig ?? null)};
    if (!stillEligible) this.attempt.set(id, this.d.now());
    const task = this.get(this.detailPath(id), undefined, stillEligible && (() => {
      if (!stillEligible()) return false;
      this.attempt.set(id, this.d.now());
      return true;
    }), request)
      .then(data => {
        if (request.unsent) {
          if (previous === undefined) this.attempt.delete(id);
          else this.attempt.set(id, previous);
        }
        if (data) {
          this.lastDetail.set(id, this.captureTimes?.get(data) ?? this.d.now());
          this.stat.details++;
        }
        return data;
      })
      .finally(() => this.pending.delete(id));
    this.pending.set(id, task);
    return task;
  }
  wanted() { const w = (this.d.plan() || {}).wanted; return Array.isArray(w && w[this.site]) ? [...new Set(w[this.site].map(String))] : []; }
  hot() { const p = this.d.plan() || {}; const fresh = Number.isFinite(p.at) && this.d.now() - p.at < 60; const h = p.hot; return fresh && Array.isArray(h && h[this.site]) ? [...new Set(h[this.site].map(String))] : []; }
  // Riadky plánu detailov: brána posiela `detail[site]` = [id, target, prior, start, keys, capture,
  // incomplete, single_ok, eligible_keys]. `target` = čas ďalšieho detailu, `keys` = počet expirujúcich
  // použiteľných kľúčov (null = ešte bez detailu), `capture` = čas posledného detailu podľa brány
  // (dôvera v počty kľúčov), `eligible_keys` = štrukturálna splnenosť nezávislá od expirácie.
  // Starší plán nesie len `wanted`; riadky bez 9. poľa používajú `keys` ako proxy splnenosti.
  rows() {
    const p = this.d.plan() || {}, frag = p.detail && p.detail[this.site];
    if (Array.isArray(frag)) {
      if (this.site === 'nike' && this.priorityRows?.plan === frag) return this.priorityRows.rows;
      const out = [];
      for (const r of frag) {
        if (!Array.isArray(r) || r.length < 3 || r[0] === null || r[0] === undefined) continue;
        const target = Number(r[1]);
        if (!Number.isFinite(target)) continue;
        const row = {id: String(r[0]), target, prior: r[2] === 1 || r[2] === true,
          start: r[3] === null || r[3] === undefined || !Number.isFinite(Number(r[3])) ? null : Number(r[3])};
        if (this.site === 'nike' && r.length >= 6) {
          row.keys = Number.isFinite(r[4]) ? r[4] : null;
          row.capture = Number.isFinite(r[5]) ? r[5] : 0;
          row.incompleteCount = r.length >= 7 && Number.isFinite(r[6]) ? r[6] : 0;
          row.singleOk = r.length >= 8 && (r[7] === 1 || r[7] === true);
          row.eligibleKeys = r.length >= 9 && Number.isFinite(r[8]) ? r[8] : undefined;   // undefined = proxy z keys
        }
        out.push(row);
      }
      if (out[0]?.capture !== undefined) {
        for (const row of out) if (row.capture === undefined) { row.keys = null; row.capture = 0; row.incompleteCount = 0; row.singleOk = false; }
        this.priorityRows = {plan: frag, rows: out};
      }
      return out;
    }
    return this.wanted().map(id => ({id, prior: this.lastDetail.has(id), start: null,
      target: (this.lastDetail.get(id) || 0) + REFRESH_SEC}));
  }
  eligible(row, now) { return row.start === null || row.start - now > EXPIRY_SEC; }
  firstReserve() { return this.batch > 1 ? Math.max(1, Math.min(this.batch - 1, Math.floor(this.batch * FIRST_SHARE))) : 0; }
  // Štrukturálna splnenosť pre výpočet kandidátov: zápas má použiteľné kľúče trhov (`eligibleKeys`,
  // r[8]); staršie riadky bez 9. poľa používajú expirujúce kľúče ako proxy. Overené prekrytie ani
  // boost nie sú podmienkou – horizon cadence patrí všetkému, čo vie vstúpiť do generovania.
  eligibleForCalc(row) {
    if (Number.isFinite(row.eligibleKeys)) return row.eligibleKeys > 0;
    return row.keys > 0;
  }
  deadlineAge(row, now, goal) {
    return this.eligibleForCalc(row) && row.start !== null && row.start - now <= 21600
      ? Math.min(this.candidateTtlSec, Math.max(goal * 2, 90)) : this.candidateTtlSec;
  }
  goalSec(row, now, overlap) {
    const horizon = (row.start ?? Infinity) - now;
    // Základ cadence: horizont platí pre štrukturálne použiteľné zápasy (bez ohľadu na overené
    // prekrytie – s prázdnou mapou prekrytí nesmie <6 h ponuka hnijúť na pozadí 240 s). Bez
    // použiteľných kľúčov ide riadok na pozadie. Násobiteľ `overlapFactor` je oddelená vec:
    // zrýchľuje len overená identita/živý boost, zastaraný súbor centrálne vypne.
    const eligible = this.eligibleForCalc(row);
    const base = !eligible || (!overlap.stale && !refreshPriority(overlap, row.id)) ? HORIZON_GOALS.unmatched_bg
      : horizon <= 3600 ? HORIZON_GOALS.lt_1h
      : horizon <= 21600 ? HORIZON_GOALS.h1_6
      : horizon <= 86400 ? HORIZON_GOALS.h6_24
      : HORIZON_GOALS.gt_24h;
    return Math.max(15, base * overlapFactor(overlap, row.id));
  }
  // Plán vie o poslednom detaile? `capture` (r[5]) je čas detailu, ktorý brána pozná; ak je môj
  // novší detail ešte neingestovaný (fronta/upload), počty kľúčov v riadku sú zastaralé.
  // Ak však plán detail nevidí ani po `STALE_VETO_EXPIRE_SEC` (90 s – zahodený upload / parse_error),
  // veto vyprší, aby zberač mohol expirujúce kľúče včas zachrániť.
  keysTrusted(row, now = this.d.now()) {
    const last = this.lastDetail.get(row.id);
    if (!(last > (row.capture || 0) + 0.1)) return true;
    return Number.isFinite(now) && now - last >= STALE_VETO_EXPIRE_SEC;
  }
  // Podpis dôkazov riadka plánu o zápase (bez `target`, ktorý sa posúva časom). Zmena kľúčov,
  // potvrdenia, začiatku, single-market stavu alebo neúplnosti ruší odstup prázdneho detailu.
  emptySignature(row) {
    const num = v => v === null || v === undefined || !Number.isFinite(Number(v)) ? 'n' : Math.round(Number(v) * 10);
    return [row.prior ? 1 : 0, num(row.keys), num(row.capture), num(row.start),
      row.singleOk ? 1 : 0, row.eligibleKeys === undefined ? 'p' : num(row.eligibleKeys), num(row.incompleteCount)].join('|');
  }
  // Okno sa uplatní iba na riadok bez použiteľných kľúčov: plán hlási kľúče = môžu existovať skutočné
  // kurzy, takže sa neodkladá nič. C4 overenie a hot lane idú mimo tejto metódy. Počet preskočení
  // (`emptyCooldownSkips`) ráta vyhodnotenia riadka, nie unikátne požiadavky.
  emptyCooldownBlocks(row, now = this.d.now()) {
    const cd = this.#emptyCooldowns;
    if (!cd || (row.keys ?? 0) > 0 || (row.eligibleKeys ?? 0) > 0) return false;
    return cd.blocks(row.id, this.emptySignature(row), now);
  }
  spareDue(row, now, overlap, elapsed) {
    if (this.site !== 'nike' || elapsed < RETRY_SEC || !this.eligibleForCalc(row) || overlap.stale ||
        !(overlap.fixtures?.[row.id]?.compatible_market_families > 0) || !this.due(row.id, RETRY_SEC, now)) return false;
    const tier = overlapTier(overlap, row.id);
    return tier === 'active_arb' || (row.start != null && row.start - now <= 3600 && tier !== 'unmatched');
  }
  // Ceny treba obnoviť? Splatnosť cadence (vek ≥ cieľ horizontu/splnenosti) alebo dôveryhodne
  // expirujúce použiteľné kľúče trhov. Zdieľané nextPriority aj re-validáciou pri exekúcii.
  rowDue(row, now, overlap) {
    if (row.keys === null || row.keys === undefined) return true;      // prvý detail: vždy
    const goal = this.goalSec(row, now, overlap);
    const elapsed = Math.max(0, now - Math.max(row.capture || 0, this.attempt.get(row.id) || 0));
    return elapsed >= goal || (row.keys > 0 && this.keysTrusted(row, now)) || this.spareDue(row, now, overlap, elapsed);
  }
  nextPriority(rows, now, tried, {dryRun = false} = {}) {
    let first, fair, useful, usefulBg, spare, deadline, slack = Infinity, score = 0, scoreBg = 0;
    const overlap = overlapSnapshot(this.d.plan(), this.site);
    // Zastaraný signál nesmie zrýchliť skóre cez `overlapTier` (nemá vlastnú kontrolu stale):
    // na skórovanie sa použije neutralizovaná snímka bez záznamov – živý explicitný boost ostáva.
    const scoring = overlap.stale
      ? {signalVersion: overlap.signalVersion, stale: true, fixtures: {}, boostSet: overlap.boostSet}
      : overlap;
    const ageOf = r => Math.max(r.capture || 0, this.attempt.get(r.id) || 0);
    const earlier = (a, b) => (a.start ?? Infinity) < (b.start ?? Infinity)
      || (a.start === b.start && a.id < b.id);
    const older = (a, b) => !b || ageOf(a) < ageOf(b) || (ageOf(a) === ageOf(b) && earlier(a, b));
    const halfLife = this.candidateTtlSec / 2;
    let missed = 0, vetoes = 0, skips = 0;
    let priority = 0, priorityRow = null, priorityGain = 0, prioritySlack = Infinity;
    for (const r of rows) {
      if (tried?.has(r.id) || this.pending.has(r.id) || !this.eligible(r, now)) continue;
      // Úloha už čaká vo fronte poolu (v zahltení cez 10 s): re-pick by spálil slot dávky duplicitou.
      if (this.inflightDetails.has(r.id)) { skips++; continue; }
      // Naozaj prázdny detail čaká na ďalší pokus (#102); zmena riadka plánu okno ruší okamžite.
      if (this.emptyCooldownBlocks(r, now)) { if (!dryRun) this.stat.emptyCooldownSkips++; continue; }
      // 1-trhový zápas potvrdený zoznamom: preskočí detail až do periodickej kontroly (`row.target`).
      if (r.singleOk && now < r.target) { if (!dryRun) this.stat.singleSkipped++; continue; }
      const lastAt = ageOf(r);
      const elapsed = Math.max(0, now - lastAt);
      // Opakovane neúplný detail má exponenciálny backoff a nesmie vyžrať rezervu pre naozaj nové zápasy.
      const incBackoff = r.keys === null && (r.incompleteCount || 0) > 0
        ? Math.min(INCOMPLETE_MAX_SEC, INCOMPLETE_BASE_SEC * (2 ** Math.min(4, r.incompleteCount - 1)))
        : 0;
      const incDue = incBackoff > 0 && elapsed >= incBackoff;
      if (incBackoff > 0 && !incDue) continue;
      const goal = this.goalSec(r, now, scoring);
      const emergency = r.keys > 0 && this.keysTrusted(r, now);
      const cadenceDue = elapsed >= goal;
      const minGap = r.keys === null ? RETRY_SEC : Math.min(REFRESH_SEC, Math.max(RETRY_SEC, goal * 0.5));
      if (r.keys > 0 && !emergency && this.due(r.id, minGap, now)) vetoes++; // len skutočné veto (za minGap), nie čerstvý detail
      if (emergency || cadenceDue) missed++;
      if (!cadenceDue && !emergency && r.keys !== null) {
        // Len nevyužitý slot: ani jediný splatný detail pozadia nesmie ustúpiť prekrytiu.
        if (!useful && !usefulBg && !first && !fair && older(r, spare) && this.spareDue(r, now, scoring, elapsed)) spare = r;
        continue;
      }
      if (!this.due(r.id, minGap, now)) continue;
      // Prvý detail má vlastný slot. Každý piaty slot dostane najstarší splatný už od polovice TTL.
      if (r.keys === null && !incBackoff) {
        if (older(r, first)) first = r;
      } else if (incDue || (r.keys !== null && cadenceDue && elapsed >= halfLife)) {
        if (older(r, fair)) fair = r;
      }
      // Obnova len keď ceny treba: splatnosť cadence alebo dôveryhodne expirujúce kľúče. Čerstvý
      // kvalifikovaný riadok sa neopakuje – slot patrí objavovaniu, pozadiu alebo splatným obnovám.
      if (!(cadenceDue || emergency)) continue;
      // age / goal(horizon) s váhou počtu trhov a overlap boostu. Núdzový riadok (expirujúce kľúče)
      // sa skóruje aspoň ako plne splatný: jeho kľúče expirujú do `_REFRESH_LEAD` sekúnd.
      const horizon = (r.start ?? Infinity) - now;
      const pScore = priorityScore(scoring, r.id, {ageSec: emergency ? Math.max(elapsed, goal) : elapsed,
        targetSec: goal, startInSec: horizon});
      // Výnos detailu poznáme aj pred prvou expiráciou. V polovici TTL má vek dvojnásobnú váhu;
      // od 80 % TTL (240 s v unified_300s) sa zápas povýši, aby stihol obnovu pred vypršaním.
      const keys = emergency ? r.keys : (r.eligibleKeys || 0);
      const keyBoost = 1 + Math.log2(1 + Math.min(64, keys)) * 0.35;
      const expiryBoost = elapsed >= this.candidateTtlSec * 0.8 ? 4 : 1;
      const gain = pScore * keyBoost * (1 + (elapsed / halfLife) ** 2) * expiryBoost;
      const rank = refreshPriority(scoring, r.id);
      if (rank >= priority && rank) {
        const left = r.prior && this.eligibleForCalc(r) ? this.deadlineAge(r, now, goal) - elapsed : Infinity;
        const slack = left <= 15 ? left : Infinity;
        if (rank > priority || slack < prioritySlack || (slack === prioritySlack && gain > priorityGain)) {
          priorityRow = r; priority = rank; priorityGain = gain; prioritySlack = slack;
        }
      }
      // Štrukturálne splatné (použiteľné pre výpočet) majú v lane vždy prednosť pred nepoužiteľnými
      // alebo neznámymi: tie lane zaplnia, len keď splatný splatný kandidát neexistuje.
      if (this.eligibleForCalc(r)) {
        const left = this.deadlineAge(r, now, goal) - elapsed;
        if (r.prior && left <= 15 && (left < slack || (left === slack && older(r, deadline)))) {
          deadline = r; slack = left;
        }
        if (gain > score || (gain === score && older(r, useful))) {
          useful = r; score = gain;
        }
      } else if (gain > scoreBg || (gain === scoreBg && older(r, usefulBg))) {
        usefulBg = r; scoreBg = gain;
      }
    }
    if (!dryRun) {
      this.stat.missedDeadlines = missed;
      this.stat.staleKeysVetoes += vetoes;
      this.stat.inflightSkips += skips;
    }
    if (priorityRow) return [priorityRow, 'useful'];
    const refresh = deadline || useful || usefulBg;
    const turn = this.turn % PRIORITY_SHARE;
    if (turn === 0 && fair) return [fair, 'fair'];
    if (turn === 1 && first) return [first, 'first'];
    if (refresh) return [refresh, 'useful'];
    if (first) return [first, 'first'];
    if (fair) return [fair, 'fair'];
    if (spare) return [spare, 'useful'];
    return null;
  }
  uploadFull() {
    // Leave room for in-flight responses, catalogue pages and C4. Never wait inside the pool.
    const q = this.d.uploadQueue;
    return q && (q.up.queue.length * 2 >= q.budget.keep || q.up.bytes * 2 >= q.budget.bytes);
  }
  async priorityDetails(rows) {
    // Paralelný worker pool cez Wave 0 pool.mjs; všetky workery zdieľajú jeden AdaptiveRate.pace() v get().
    const tried = new Set();
    const workers = this.detailWorkers();
    const pool = this.ensurePool();
    let picked = 0;
    let latestRows = rows;
    const runWorker = async () => {
      while (picked < this.batch && !this.blocked() && !this.uploadFull()) {
        const choice = this.nextPriority(latestRows, this.d.now(), tried);
        if (!choice) break;
        const [row, lane] = choice;
        tried.add(row.id);
        picked++;
        const layer = lane === 'first' ? 'discovery' : lane === 'fair' ? 'background' : 'refresh';
        this.inflightDetails.add(row.id);          // aj čakajúca vo fronte: re-pick by spálil slot
        const sub = pool.submit('detail:' + row.id, () => this.detail(row.id, () => {
          const latest = this.rows(), current = latest === latestRows ? row : latest.find(r => r.id === row.id);
          if (!current || !this.eligible(current, this.d.now())) return false;
          // Re-validácia pri exekúcii (fronty > 10 s): pôvodne splatný pick medzitým mohol odpadnúť –
          // prehľad obnovil expirujúce kľúče alebo iný kanál potvrdil ceny. Požiadavka by nič nepriniesla.
          if (current.keys !== null && current.keys !== undefined && !this.rowDue(current, this.d.now(), overlapSnapshot(this.d.plan(), this.site))) {
            this.stat.recheckAborts++;
            return false;
          }
          this.turn++;
          this.lanes[lane] = (this.lanes[lane] || 0) + 1;
          if (row.keys === null && (row.incompleteCount || 0) > 0) this.stat.incompleteRetries++;
          return true;
        }, {reason: detailReason(row), emptySig: this.emptySignature(row)}), {layer, priority: lane === 'useful' ? 5 : 10});
        await sub.promise.catch(() => {});
        this.inflightDetails.delete(row.id);
        latestRows = this.rows();
      }
    };
    await Promise.all(Array.from({length: Math.min(workers, this.batch)}, runWorker));
  }
  hasDueWork() {
    const now = this.d.now(), rows = this.rows();
    if (rows[0]?.capture !== undefined) return this.nextPriority(rows, now, undefined, {dryRun: true}) !== null;
    return rows.some(r => this.eligible(r, now) && (!r.prior || r.target <= now) && this.due(r.id, REFRESH_SEC, now));
  }
  // Cielené overenie / revalidácia jedného zápasu pred publikáciou (Wave 0 C4 verify hook).
  async verifyFixture(item) {
    const id = String(item?.fixture_id ?? item?.id ?? '');
    if (!id) return {ok: false, status: 'invalid_request', deduplicated: false};
    if (this.blocked()) return {ok: false, status: 'source_unavailable', deduplicated: false};
    const now = this.d.now();
    const deadline = Number.isFinite(item?.deadline_at) ? item.deadline_at : Infinity;
    if (now >= deadline) return {ok: false, status: 'timeout', deduplicated: false};
    // Gateway už vylúčil lokálny shortcut. Aj neforcerovaný lístok potrebuje capture po dispatchi
    // a synchrónne potvrdenie prijatia bránou (`waitForReceipt: true`) pred `/api/ingest-verify-result`.
    this.verifyWanted ??= new Map();
    this.verifyWanted.set(id, (this.verifyWanted.get(id) || 0) + 1);
    const pool = this.ensurePool();
    const submit = () => pool.submit('detail:' + id, () => this.detail(id,
      () => !this.disposed && !this.blocked() && this.d.now() < deadline,
      {waitForReceipt: true}), {
      layer: 'publish_verify', priority: 1, deadline: Number.isFinite(deadline) ? deadline : null,
    });
    let dedup = false, data = null;
    try {
      const sub = submit();
      dedup = sub.deduplicated || this.pending.has(id);
      data = await sub.promise.catch(() => null);
      // Bežný detail mohol mať capture pred lístkom alebo odišiel asynchrónne bez receipt potvrdenia.
      if (data && (this.captureTimes?.get(data) < now || !this.receiptConfirmed?.has(data))
          && !this.disposed && !this.blocked() && this.d.now() < deadline) {
        data = await submit().promise.catch(() => null);
      }
    } finally {
      const left = (this.verifyWanted.get(id) || 1) - 1;
      if (left <= 0) this.verifyWanted.delete(id); else this.verifyWanted.set(id, left);
    }
    if (this.blocked()) { this.stat.verifyFail++; return {ok: false, status: 'source_unavailable', deduplicated: dedup}; }
    if (this.d.now() >= deadline) { this.stat.verifyFail++; return {ok: false, status: 'timeout', deduplicated: dedup}; }
    if (!this.disposed && data && this.captureTimes?.get(data) >= now && this.receiptConfirmed?.has(data)) {
      this.stat.verifyOk++;
      return {ok: true, status: 'refreshed', confirmed_at: this.lastDetail.get(id) || this.d.now(), deduplicated: dedup};
    }
    this.stat.verifyFail++;
    return {ok: false, status: 'fetch_failed', deduplicated: dedup};
  }
  attachVerifyPoller(api) {
    this.verifyPoller = createVerifyPoller({
      api, site: this.site, generation: this.d.generation,
      onVerify: async item => (await this.verifyFixture(item)).ok,
      isOff: () => !Number.isSafeInteger(this.d.generation) || this.d.generation <= 0 || this.disposed || this.blocked(),
      now: () => this.d.now(),
    });
    return this.verifyPoller;
  }
  // Obnova cien a prvý detail. Priority: ceny po svojom targete (najstaršie prvé), prvý detail má
  // zaručený podiel dávky a medzi sebou sa strieda (najdlhšie neattemptovaný prvý), takže nové zápasy
  // nevytlačia obnovu už ponúkaných cien. Zápas, ktorý začne skôr než detail stihne prísť, sa preskočí.
  async details() {
    const rows = this.rows();
    if (!rows.length) { this.stat.missedDeadlines = 0; return; }
    if (rows[0]?.capture !== undefined) return this.priorityDetails(rows);
    const now = this.d.now(), refresh = [], first = [];
    for (const r of rows) {
      if (!this.eligible(r, now)) continue;
      (r.prior ? refresh : first).push(r);
    }
    refresh.sort((a, b) => a.target - b.target);
    first.sort((a, b) => (this.attempt.get(a.id) || 0) - (this.attempt.get(b.id) || 0));
    const due = refresh.filter(r => r.target <= now);
    const picked = new Set(), todo = [];
    const fill = (pool, room, cap) => {
      let n = 0;
      for (const r of pool) {
        if (todo.length >= room || n >= cap) break;
        // Legacy plán (staršia brána) má vlastnú obnovu REFRESH_SEC; okno prázdnych detailov je
        // kratšie (EMPTY_PROBE_SEC), takže tam nikdy neblokuje a netreba ho ani počítať.
        if (picked.has(r.id) || !this.due(r.id, REFRESH_SEC)) continue;
        picked.add(r.id); todo.push(r); n++;
      }
    };
    const reserve = this.firstReserve();
    fill(due, this.batch - reserve, this.batch);    // ceny po targete: zvyšok dávky (rezerva pre prvé detaily)
    fill(first, this.batch, reserve);               // prvý detail: zaručený, ale konečný podiel
    fill(due, this.batch, this.batch);              // rezerva sa vráti obnove, keď nové zápasy nie sú
    fill(first, this.batch, this.batch);            // a naopak voľné miesto patrí novým zápasom
    await this.pool(todo, r => { if (this.due(r.id, REFRESH_SEC)) return this.detail(r.id, undefined, {reason: 'legacy', emptySig: this.emptySignature(r)}); }, this.K);
  }
  async hotOnce() {      // zápasy blízko surebetu: detail každých 6 s (štartujúci sa už neobnovuje)
    const now = this.d.now(), starts = new Map(this.rows().map(r => [r.id, r.start]));
    const todo = this.hot().filter(id => this.eligible({start: starts.get(id) ?? null}, now) && this.due(id, this.hotSec));
    await this.pool(todo, id => { if (this.due(id, this.hotSec)) return this.detail(id, undefined, {reason: 'hot'}); }, Math.min(3, this.K));
  }
  hasCadencePressure() {
    const now = this.d.now(), rows = this.rows();
    if (rows[0]?.capture === undefined) return false;
    const overlap = overlapSnapshot(this.d.plan(), this.site);
    const scoring = overlap.stale
      ? {signalVersion: overlap.signalVersion, stale: true, fixtures: {}, boostSet: overlap.boostSet}
      : overlap;
    for (const r of rows) {
      if (!this.eligible(r, now)) continue;
      if (r.singleOk && now < r.target) continue;
      const lastAt = Math.max(r.capture || 0, this.attempt.get(r.id) || 0);
      const elapsed = Math.max(0, now - lastAt);
      if (r.keys === null) {
        const incBackoff = (r.incompleteCount || 0) > 0
          ? Math.min(INCOMPLETE_MAX_SEC, INCOMPLETE_BASE_SEC * (2 ** Math.min(4, r.incompleteCount - 1)))
          : 0;
        if (incBackoff === 0 || elapsed >= incBackoff) return true;
        continue;
      }
      if (elapsed >= this.goalSec(r, now, scoring) || (r.keys > 0 && this.keysTrusted(r, now))) return true;
    }
    return false;
  }
  // Adaptívne tempo: `pressure` = ceny chýbajú, vypršali alebo meškajú za cadence cieľom, takže tempo
  // je pod potrebou; `workload` = obmedzené čísla pre telemetriu (žiadne zoznamy – ide do stavu každých 20 s).
  pressure() {
    const p = this.d.plan() || {}, n = p.overdue && p.overdue[this.site];
    if (this.site === 'nike') {
      const rows = this.rows();
      if (!rows.length) this.stat.missedDeadlines = 0;
      else if (this.stat.missedDeadlines > 0) return true;
      if (Number.isFinite(p.refresh_due?.[this.site])) {
        if (p.refresh_due[this.site] > 0 || (p.overdue?.[this.site] || 0) > 0 || (p.pending?.[this.site] || 0) > 0) return true;
        return this.hasCadencePressure();
      }
      if (rows[0]?.capture !== undefined) return this.hasCadencePressure();
    } else if (Number.isFinite(p.refresh_due?.[this.site])) {
      return p.refresh_due[this.site] > 0;
    }
    if (Number.isFinite(n)) return n > 0;
    return this.wanted().length > 0;      // starý plán: `wanted` = chýbajúci alebo vypršaný detail
  }
  workload() {
    const now = this.d.now(), rows = this.rows();
    let pending = 0, due = 0, overdue = 0;
    const modern = this.site === 'nike' && rows[0]?.capture !== undefined;
    if (modern) {
      const overlap = overlapSnapshot(this.d.plan(), this.site);
      const scoring = overlap.stale
        ? {signalVersion: overlap.signalVersion, stale: true, fixtures: {}, boostSet: overlap.boostSet}
        : overlap;
      for (const r of rows) {
        if (!this.eligible(r, now)) continue;
        if (!r.prior) { pending++; continue; }
        if (r.singleOk && now < r.target) continue;
        const local = this.lastDetail.get(r.id) || 0;
        const cap = r.capture || 0;
        // Novší lokálny detail uznáme len v rámci okna ingest/plan lagu (90 s); zahodený upload ostane priznaný.
        const lastAt = local > cap + 0.1 && now - local < STALE_VETO_EXPIRE_SEC ? local : cap;
        const elapsed = Math.max(0, now - lastAt);
        const goal = this.goalSec(r, now, scoring);
        const emergency = r.keys > 0 && this.keysTrusted(r, now);
        if (elapsed >= goal || emergency) due++;
        // Po lehote (`overdue`): pre použiteľné <6 h zápasy 2× cieľ (min 90 s, max TTL),
        // pre vzdialené (>6 h) a pozadie (`unmatched_bg`) skutočná hranica TTL (300 s v unified_300s).
        if (elapsed >= this.deadlineAge(r, now, goal)) overdue++;
      }
    } else {
      for (const r of rows) {
        if (!this.eligible(r, now)) continue;
        if (!r.prior) { pending++; continue; }
        if (r.target <= now) due++;
        if (r.target + REFRESH_SEC <= now) overdue++;     // target = posledné potvrdenie + REFRESH_SEC
      }
    }
    const pass = this.pass, p = this.d.plan() || {};
    // Bounded numerická telemetria (<=16 polí pre kompatibilitu s test-nike.mjs a panelom).
    const summary = {plan_rows: rows.length, pending, due, overdue, hot: this.hot().length, batch: this.batch,
      first_reserve: this.firstReserve(), discovering: pass ? 1 : 0, pages: pass ? pass.pages : 0,
      chains: pass ? pass.total : 0, budget: this.discoveryBudget(), plan_age: Number.isFinite(p.at) ? Math.round(now - p.at) : -1};
    if (rows[0]?.capture !== undefined) Object.assign(summary, {
      useful_due: p.refresh_due?.[this.site] ?? 0, missed_deadlines: this.stat.missedDeadlines,
      list_ok: this.stat.lists, detail_ok: this.stat.details,
    });
    return summary;
  }
  async round({asyncLists = false} = {}) {
    this.stat.roundAt = this.d.now();
    const listDue = !this.listsPromise && !this.uploadFull() && (this.pass !== null
      ? this.d.now() - this.listAt >= this.roundSec - 0.5
      : (this.listAt === 0 || this.d.now() - this.listAt >= this.listIntervalSec - 0.5));
    if (listDue) {
      this.listAt = this.d.now();
      const lp = this.lists().catch(err => {
        this.stat.err = String(err?.message || err).slice(0, 80);
      }).finally(() => {
        if (this.listsPromise === lp) this.listsPromise = null;
      });
      this.listsPromise = lp;
    }
    // Pomalá strana katalógu nesmie blokovať 8 detailových workerov na bariére kola (`asyncLists` v `runRounds`).
    // Priame volanie `round()` ostáva deterministické (počká na obe vetvy).
    const beforeDetails = this.stat.details;
    const waitLists = !asyncLists && this.listsPromise ? this.listsPromise : null;
    const results = await Promise.allSettled([waitLists, this.details()]);
    const failed = results.find(r => r.status === 'rejected');
    if (failed) this.stat.err = String(failed.reason?.message || failed.reason).slice(0, 80);
    if (asyncLists && this.listsPromise && this.stat.details === beforeDetails && !this.hasDueWork()) {
      await this.listsPromise;
    }
    this.stat.roundEnd = this.d.now(); this.stat.rounds++;
    for (const m of [this.lastDetail, this.attempt]) while (m.size > 5000) m.delete(m.keys().next().value);
  }
  nikePhase() {
    if (this.adaptive.paused()) return 'paused';
    return this.stat.ok && this.stat.lastOk >= this.adaptive.backoff ? 'ingesting' : 'recovering';
  }
  state() {       // rovnaký tvar ako hlásenie karty rozšírenia -> panel ukáže stav bez zmeny servera
    const n = this.d.now(), ago = t => t ? Math.round(n - t) : -1, s = this.stat;
    return {site: this.site, tab: 'automat', born: ago(s.born), collect: true, rps: +this.rate.toFixed(2), hidden: false, leader: true, lock_other_age: -1,
      ...(this.site === 'nike' ? {nike_lifecycle: this.nikePhase(), stale_keys_vetoes: s.staleKeysVetoes,
        recheck_aborts: s.recheckAborts, inflight_skips: s.inflightSkips, worker_activation: this.detailWorkers(),
        inflight_details: this.inflightDetails.size,
        empty_cooldowns: this.#emptyCooldowns ? this.#emptyCooldowns.snapshot(n) : null,
        empty_cooldowns_recorded: s.emptyCooldowns, empty_cooldown_skips: s.emptyCooldownSkips} : {}),
      adaptive_rate: this.adaptive.snapshot(this.workload?.() ?? null),
      blocked_for: this.blocked() ? Math.max(0, Math.round(this.blockedUntil - n)) : 0, wanted: this.wanted().length, hot: this.hot().length, hybrid: false, fill: 0,
      rounds: s.rounds, round_start: ago(s.roundAt), round_end: ago(s.roundEnd), running: s.roundAt > s.roundEnd, ok: s.ok, fail: s.fail, timeout: s.timeout,
      last_ok: ago(s.lastOk), last_fail: ago(s.lastFail), last_status: s.lastStatus, tick: 0, err: s.err || '',
      freshness_mode: this.freshnessMode, candidate_ttl_sec: this.candidateTtlSec, list_mode: this.listMode,
      worker_pool: this.workerPool ? this.workerPool.status() : {active_workers: 0, worker_limit: this.detailWorkers(), queued: 0, deduplicated: 0, by_layer: {}},
      rtt_ms: this.rttPercentilesMs(), lanes: {...this.lanes},
      single_skipped: s.singleSkipped, incomplete_retries: s.incompleteRetries, verify_ok: s.verifyOk, verify_fail: s.verifyFail};
  }
  // Hlavná slučka; skončí, keď `stopped()` alebo keď stránka prestane odpovedať (volajúci kartu otvorí znova).
  async run(stopped) {
    if (!this.verifyPoller) return this.runRounds(stopped);
    // Kolo 60 detailov môže trvať dlhšie než celý deadline overenia.
    let busy = false;
    const poll = async () => {
      if (busy || stopped() || this.disposed || this.blocked()) return;
      busy = true;
      try { await this.verifyPoller.pollOnce(); }
      catch { /* nedostupná brána: lístok ostáva pod vlastným deadlinom */ }
      finally { busy = false; }
    };
    const timer = setInterval(poll, 1000);
    try {
      void poll();
      return await this.runRounds(stopped);
    } finally {
      clearInterval(timer);
    }
  }
  async runRounds(stopped) {
    let stateAt = 0, hotBusy = false, previousPhase;
    this._stopping = false;
    this._stopped = stopped;
    try {
      for (;;) {
        if (stopped()) return 'stopped';
        if (this.wrongHost >= 3) return 'page';
        if ((this.pageFail || 0) >= 8) {
          if (this.site !== 'nike') return 'page';
          if (!this.adaptive.paused()) {
            if (await this.d.evalAsync('location.origin').catch(() => null) !== this.origin) return 'page';
            this.pageFail = 0;
          }
        }
        const n = this.d.now();
        const phase = this.site === 'nike' ? this.nikePhase() : undefined;
        if (phase !== previousPhase || n - stateAt >= 20) {
          if (phase && phase !== previousPhase) this.d.say?.(`${this.label}: ${phase}`);
          previousPhase = phase;
          stateAt = n;
          try { await this.d.upload({url: this.origin + '/__surebet_state', body: null, data: this.state()}); } catch (_) {}
        }
        if (!this.blocked()) {
          if (!hotBusy && !this.uploadFull()) { hotBusy = true; this.hotOnce().catch(() => {}).finally(() => { hotBusy = false; }); }
          const before = this.stat.details;
          await this.round({asyncLists: this.site === 'nike'});
          // Kým ostáva splatná práca v detailoch a kolo spravilo pokrok, neuspi slučku na 1 s;
          // tempo drží AdaptiveRate / sieťový permit. Pri prázdnom kole alebo chybe spánok ostáva.
          if (this.site === 'nike' && this.stat.details > before && !stopped() && !this.uploadFull() && this.hasDueWork()) continue;
        }
        await this.d.sleep(this.site === 'nike' && this.uploadFull() ? 100 : 1000);
      }
    } finally {
      this._stopping = true;
      try {
        if (this.listsPromise) await this.listsPromise.catch(() => {});
      } finally {
        this._stopping = false;
        this._stopped = null;
      }
    }
  }
}
