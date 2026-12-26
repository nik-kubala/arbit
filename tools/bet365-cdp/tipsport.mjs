// Samostatný zberač Tipsportu (prematch) – verejná ponuka tipsport.sk v neprihlásenej karte automatu.
// Každú požiadavku vykoná otvorená stránka tipsport.sk (fetch v jej kontexte), plánuje ich tento program.
// Zásady: len čítanie ponuky, žiadne prihlásenie, žiadne obchádzanie blokád; tempo riadi jediný zdieľaný
// AdaptiveRate (strop = operátorom žiadané maximum z d.bookConfig, technický strop 10 req/s – nie autorizácia).
// Pri 401/403/407/429/challenge sa zber zastaví a hlási bráne; trvalý zákaz vlastní brána (plan.disabled).
// Výnimky s doloženým významom (6.12.2026): 401 SESSION_DOES_NOT_EXIST po platnej relácii = vypršaná relácia
// (nová karta /kurzy; pri bezprostrednom 401 SESSION_DOES_NOT_EXIST na čerstvej karte po vypršaní je povolené
// najviac 1 ohraničené opakovanie s trvalým cross-episode cooldownom), 429 API_RATE_LIMIT_REACHED = pauza +
// naučený nižší strop; tretí taký limit za hodinu zastaví.
// blockedUntil ukazuje neskorší koniec zákazu alebo adaptívnej pauzy; do stavu zákazu patrí len deniedUntil.
//
// Vrstvy:
//   objavovanie: POST /rest/offer/v2/offer?limit=3000 – široký zoznam bez filtra športu, stránkovanie
//     podľa pagination.nextPage tela; čiastkový alebo opakovaný pass NIKDY nie je úplný.
//   v3 pohľady:  POST /rest/offer/v3/offer?limit=3000 – jeden matchView pre viac športov naraz; vyberajú
//     sa len pohľady deklarované katalógom (+ operátorom povolená diagnostická sonda), podľa dopytu
//     prioritných zápasov. Každé šieste bežné opakovanie bez meraného výnosu dá priestor najstaršiemu
//     aktívnemu pohľadu po pomalej perióde (štandardne 6 × 180 s). Exact a prvé čítania majú prednosť.
//   detail:      GET /rest/offer/v3/matches/ID?fromResults=false – plná štruktúra zápasu; cielený fallback
//     pre čakajúce verify žiadosti (C4), zlúčený podľa zápasu (jedna požiadavka, žiadna druhá fronta).
import {siteOff, looksHtml} from './plan.mjs';
import {coopAttempt} from './browser-budget.mjs';
import {AdaptiveRate, restrictedStatus, retryAfter, statusOf} from './adaptive-rate.mjs';
import {listScan, detailScan, scanForConfirmation} from './tipsport-cells.mjs';
import {MatchBook, ViewBook, planNext, pickDetail, pickLane, ingestList, ingestDetail, targetFor, reconcileViews, DEFAULT_DETAIL_TARGETS} from './tipsport-plan.mjs';
import {VerifyRegistry} from './tipsport-verify.mjs';

export const TIPSPORT_ORIGIN = 'https://www.tipsport.sk';
export const TIPSPORT_HOME = TIPSPORT_ORIGIN + '/kurzy';
export const LIST_PATH = '/rest/offer/v2/offer?limit=3000';
export const VIEW_PATH = '/rest/offer/v3/offer?limit=3000';
export const ENVELOPE_SCHEMA = 'tipsport-cdp-upload/1';
// Bezpečnostný strop strán jedného discovery passu: reálne dáta končia skôr, ale nemá zmysel držať
// pass otvorený donekonečna, ak by server súvisle hlásil `nextPage` (chýbajúci tail sa doberie v ďalšom passe).
const PAGE_SAFETY_LIMIT = 500;
// Ohraničená obnova čerstvej relácie tesne po vypršaní preukázateľne platnej relácie (stat.ok > 0):
// najviac 1 čisté otvorenie novej karty pri úvodnom 401 SESSION_DOES_NOT_EXIST v okne 180 s po vypršaní,
// s trvalým cross-episode/cross-restart cooldownom 600 s (zabráni akejkoľvek slučke; 2. po sebe idúce 401,
// studený štart bez nedávneho vypršania aj akýkoľvek iný 401/403/407/429/challenge ihneď zastavia fail-closed).
export const FRESH_SESSION_EXPIRED_WINDOW_SEC = 180;
export const FRESH_SESSION_RETRY_COOLDOWN_SEC = 600;
// Široký zoznam všetkých športov naraz (bez `type`/`id`); stránkové pokračovanie pridáva `page`
// (mechanizmus prečítaný z doloženého zberača; opakovaná stránka bez nových ID pass preruší ako neúplný).
export const listBody = ({limit = 3000, page = 1} = {}) => {
  const b = {results: false, highlightAnyTime: false, limit, order: 'DATESTART', matchViewFilters: [], withLive: false};
  if (page > 1) b.page = page;
  return b;
};
// Jeden pohľad pre viac športov naraz; `filterByDate:false` a `results:false` sú z tela archívneho zberača.
export const viewBody = (view, sportIds) => ({filterByDate: false, results: false, limit: 3000,
  matchViewFilters: sportIds.map(id => ({matchView: view, id: {superSportId: Number(id)}}))});
export const detailPath = id => `/rest/offer/v3/matches/${encodeURIComponent(id)}?fromResults=false`;
// Per-endpoint trieda latencie pre AdaptiveRate (oddeľuje multi-MB v2/v3 ponuky od rýchlych detailov,
// aby miešaný p95 nespúšťal falošnú latency brzdu; neznáme/cudzie URL vrátia undefined).
export function tipsportLatencyClass(request) {
  if (!request || typeof request !== 'object') return undefined;
  const rawUrl = request.url;
  if (typeof rawUrl !== 'string' || !rawUrl) return undefined;
  let u;
  try { u = new URL(rawUrl); } catch { return undefined; }
  if (u.protocol !== 'https:' || (u.hostname !== 'www.tipsport.sk' && u.hostname !== 'tipsport.sk')) return undefined;
  const method = typeof request.method === 'string' ? request.method.toUpperCase() : '';
  const path = u.pathname;
  if (path === '/rest/offer/v2/offer' && (!method || method === 'POST')) return 'discovery';
  if (path === '/rest/offer/v3/offer' && (!method || method === 'POST')) return 'view';
  if (path.startsWith('/rest/offer/v3/matches/') && path.length > '/rest/offer/v3/matches/'.length && (!method || method === 'GET')) return 'detail';
  return undefined;
}
const arr = v => Array.isArray(v) ? v : [];
export const countMatches = d => arr(d && d.offerSuperSports).reduce((n, ss) => !ss || typeof ss !== 'object' ? n : n + arr(ss.tabs).reduce((k, t) =>
  !t || typeof t !== 'object' ? k : k + [t, ...arr(t.subTabs)].reduce((j, x) => !x || typeof x !== 'object' ? j : j + arr(x.offerCompetitionAnnuals).reduce((q, ca) => !ca || typeof ca !== 'object' ? q : q + arr(ca.matches).length, 0), 0), 0), 0);

// host = stránka, v ktorej sa požiadavka smie vykonať (tipsport.sk).
// maxLen: strop odpovede; pohľad/zoznam nesú tisíce zápasov, preto majú vlastný (vyšší) strop.
// Žiadne hlavičky identity prehliadača ani autorizácie sa nepridávajú – je to obyčajný fetch stránky,
// ktorej reláciu (JSESSIONID z /kurzy) spravuje sám prehliadač. Pri odmietnutí sa vracia len bezpečná
// diagnostika: status, typ obsahu, cf-ray a aplikačný kód chyby z krátkeho JSON tela (errorCode Tipsportu).
export const fetchExpression = (path, body, host = 'tipsport.sk', maxLen = 6e6) => `(async () => { try {
  if (location.origin !== ${JSON.stringify(TIPSPORT_ORIGIN)}) return {s: -2, h: location.hostname};
  const r = await fetch(${JSON.stringify(path)}, {credentials: 'include', redirect: 'manual', signal: AbortSignal.timeout(20000)${body ? `, method: 'POST', headers: {'Content-Type': 'application/json'}, body: ${JSON.stringify(JSON.stringify(body))}` : ''}});
  if (r.type === 'opaqueredirect') return {s: 'redirect'};
  const diag = {http_status: r.status, retry: r.headers.get('Retry-After'), content_type: (r.headers.get('Content-Type') || '').split(';')[0].trim().slice(0, 80) || null,
    cf_ray: /^[0-9a-f]{16}-[A-Z]{3}$/.test(r.headers.get('cf-ray') || '') ? r.headers.get('cf-ray') : null};
  if (r.headers.get('cf-mitigated') === 'challenge') return {s: 'challenge', ...diag};
  if (!r.ok) {
    let error_code = null;
    if (/json/i.test(diag.content_type || '')) try {
      const t = (await r.text()).slice(0, 2000), j = JSON.parse(t);
      const c = j && (j.errorCode || (Array.isArray(j.errors) && j.errors[0] && j.errors[0].code));
      if (typeof c === 'string' && /^[A-Z0-9_]{1,64}$/.test(c)) error_code = c;
    } catch (_) {}
    return {s: r.status, ...diag, error_code};
  }
  const t = await r.text();
  return t.length > ${maxLen} ? {s: -3} : {s: 200, t, retry: diag.retry};
} catch (e) { return {s: 0, e: String(e && e.name || e).slice(0, 40)}; } })()`;

const num = v => typeof v === 'number' && Number.isFinite(v) ? v : null;
const cfgNum = (cfg, key, fallback) => {
  const v = Number(cfg && cfg[key]);
  return Number.isFinite(v) && v > 0 ? v : fallback;
};
const cfgNonNeg = (cfg, key, fallback) => {
  if (!cfg || cfg[key] === undefined || cfg[key] === null || cfg[key] === '') return fallback;
  const v = Number(cfg[key]);
  return Number.isFinite(v) && v >= 0 ? v : fallback;
};

// Telemetria jednej operácie: počty pokusov/štartov/dokončení, výsledky, bajty a výnos.
// `bytes` sú DEKÓDOVANÉ bajty JSON textu; upstream wire bajty tento transport nevie zmerať (hlási sa osobitne).
function opStat() {
  return {attempts: 0, starts: 0, completions: 0, ok: 0, fail: 0, timeout: 0, denied: 0, invalid: 0,
    bytes: 0, rows: 0, cells: 0, open_cells: 0, latency: [], codes: {}};
}
function opNote(st, ms) {
  st.latency.push(Math.max(0, Math.round(ms)));
  if (st.latency.length > 200) st.latency.shift();
}
function opQuantile(st, p) {
  if (!st.latency.length) return null;
  const s = st.latency.slice().sort((a, b) => a - b);
  return s[Math.min(s.length - 1, Math.floor(p * (s.length - 1)))];
}

export class TipsportCollector {
  // d: {evalAsync(expr) -> text, upload(item), uploadVerified(item) -> bool, verifyResult(rid, ok, err),
  //     verify() -> {by_site:{tipsport:[riadky]}}, plan(), now() s, sleep(ms), say(...), cfg, bookConfig, load(), save(obj), off(site)}
  constructor(d) {
    this.d = d;
    const c = d.cfg || {};
    const bc = d.bookConfig && typeof d.bookConfig === 'object' ? d.bookConfig : null;
    // Tempo: výhradne operátorom schválený efektívny strop z centralizovanej konfigurácie (nie autorizácia!).
    // Technický strop berie z centrály – žiadny skrytý pevný clip: effective už je min(authorized, desired,
    // technical), takže žiadna ďalšia konštanta tu tempo nesmie zmeniť. Chýbajúci efektívny strop pri
    // bookConfig = zber vypnutý (main.mjs ho aj tak vyžaduje). Bez bookConfig je zber vypnutý: runtime musí
    // mať zdieľanú konfiguráciu; žiadny tichý 1/s fallback.
    const effective = bc ? num(bc.effective_ceiling_rps) : null;
    const technical = bc ? (num(bc.technical_max_rps) ?? 10) : 10;
    const hard = bc ? Math.min(technical, effective ?? 0) : 0;
    const initial = Math.min(hard, (bc && num(bc.initial_rps)) || hard);
    // Pracovný strop je bezpečne pod tvrdým stropom 10 req/s (predvolene min(hard, 6.0)),
    // no dostatočne vysoko na udržanie celého katalógu čerstvého (<300 s TTL); tvrdý strop
    // ostáva `hard` a každá skutočná 429/403/5xx/latencia brzdí fail-closed.
    const workingDefault = hard > 0 ? Math.max(initial, Math.min(hard, 6.0)) : 0;
    const workingRaw = (bc && num(bc.working_ceiling_rps)) ?? cfgNum(c, 'tipsport_working_ceiling_rps', null);
    const workingCeiling = workingRaw !== null && hard > 0
      ? Math.min(hard, Math.max(initial, workingRaw))
      : workingDefault;
    // Adaptívny strop štartuje na pracovnom strope (nie initial); kratšie okno (120 s) a 1 zdravé
    // okno na krok zabránia viacdňovému uviaznutiu pri 0,58 req/s po historickej 429 alebo reštarte.
    const rateCfg = {
      ...c,
      tipsport_hard_max_rps: hard,
      tipsport_initial_rps: initial,
      tipsport_working_ceiling_rps: workingCeiling,
      tipsport_adaptive_ceiling_rps: workingCeiling,
      tipsport_rate_window_sec: (bc && num(bc.adaptive_window_sec)) ?? cfgNum(c, 'tipsport_rate_window_sec', 120),
      tipsport_ramp_factor: (bc && num(bc.ramp_factor)) ?? cfgNum(c, 'tipsport_ramp_factor', 1.25),
      tipsport_ramp_add: (bc && num(bc.ramp_add)) ?? cfgNum(c, 'tipsport_ramp_add', 0.75),
      tipsport_ramp_windows: (bc && num(bc.ramp_windows)) ?? cfgNum(c, 'tipsport_ramp_windows', 1),
      // Konzervatívne uvoľňovanie naučeného 429 limitu (7200 s / +4 % namiesto 3600 s / +15 %):
      // pri skutočnom upstream strope ~0,68–0,70 req/s sa tempo ustáli na ~0,63–0,66 req/s bez
      // hodinových 429 výpadkov a 60 s čiernych okien, pričom tvrdý strop 10 req/s aj 429 brzda ostávajú.
      tipsport_limit_relax_sec: (bc && num(bc.limit_relax_sec)) ?? cfgNum(c, 'tipsport_limit_relax_sec', 7200),
      tipsport_limit_relax_factor: (bc && num(bc.limit_relax_factor)) ?? cfgNum(c, 'tipsport_limit_relax_factor', 1.04),
      tipsport_limit_stale_sec: (bc && num(bc.limit_stale_sec)) ?? cfgNonNeg(c, 'tipsport_limit_stale_sec', 21600),
      // Tolerancia latencie pre Tipsport (prod detail baseline 174 ms, bežný jitter p95 ~277-380 ms):
      // predchádza falošným 3× latency brzdám (05:39-06:24Z) a pritom okamžite brzdí na skutočné preťaženie (>524 ms).
      tipsport_latency_mult: (bc && num(bc.latency_mult)) ?? cfgNum(c, 'tipsport_latency_mult', 2.5),
      tipsport_latency_add_ms: (bc && num(bc.latency_add_ms)) ?? cfgNum(c, 'tipsport_latency_add_ms', 350),
    };
    this.adaptive = new AdaptiveRate({...d, cfg: rateCfg}, 'tipsport', initial, 1.0, hard, false);
    this.adaptive.latencyClass = tipsportLatencyClass;
    if (d.networkPaced) this.networkPaced = true;   // echo pre main.mjs: kolektor networkPaced reálne implementuje
    this.hardRps = hard;
    this.workingCeilingRps = workingCeiling;
    const explicitWorkers = cfgNum(c, 'tipsport_workers', null);
    this.explicitWorkers = explicitWorkers !== null ? Math.max(1, Math.min(4, Math.floor(explicitWorkers))) : null;
    this.minWorkers = this.explicitWorkers ?? Math.max(1, Math.min(4, Math.floor(bc && Number.isInteger(bc.workers) ? bc.workers : 1)));
    this.workers = this.minWorkers;
    this.rttSec = 0.35;
    this.cfgPlan = {
      discoverySec: cfgNum(c, 'tipsport_discovery_sec', 60),
      viewSec: cfgNum(c, 'tipsport_view_sec', 180),
      neverShare: num(Number(c.tipsport_never_share)) ?? 0.25,
      backgroundShare: bc && num(bc.background_reserve_share) ? num(bc.background_reserve_share) : 0.15,
      farShare: num(Number(c.tipsport_far_share)) ?? 0.10,
      zeroStreakLimit: Math.max(1, Math.floor(cfgNum(c, 'tipsport_zero_streak', 5))),
      slowFactor: cfgNum(c, 'tipsport_slow_factor', 6),
      diagnosticProbe: c.tipsport_diagnostic_probe === true,
      discoveryShare: num(Number(c.tipsport_discovery_share)) ?? 0.2,
      backfillShare: num(Number(c.tipsport_backfill_share)) ?? 0.50,
      detailTargets: DEFAULT_DETAIL_TARGETS,
    };
    const rawSt = d.load && d.load();
    const st = rawSt && typeof rawSt === 'object' && !Array.isArray(rawSt) ? rawSt : {};
    this.deniedUntil = Number(st.blockedUntil) || 0;
    // Explicitné 429 API_RATE_LIMIT_REACHED za poslednú hodinu (epochy prijatia); prežijú novú reláciu.
    this.rateLimits = Array.isArray(st.rate_limits) ? st.rate_limits.filter(Number.isFinite) : [];
    const lastExp = st.last_session_expired && typeof st.last_session_expired === 'object' && !Array.isArray(st.last_session_expired)
      ? st.last_session_expired : null;
    this.lastSessionExpiredAt = num(lastExp && lastExp.received_at);
    const hasRotRetry = st.session_rotation_retry !== undefined && st.session_rotation_retry !== null;
    const rotRetry = hasRotRetry && typeof st.session_rotation_retry === 'object' && !Array.isArray(st.session_rotation_retry)
      ? st.session_rotation_retry : null;
    this.sessionRotationRetry = !hasRotRetry ? null
      : (rotRetry && num(rotRetry.used_at) !== null && num(rotRetry.for_expired_at) !== null
        ? {for_expired_at: num(rotRetry.for_expired_at), used_at: num(rotRetry.used_at)}
        : {corrupt: true});
    this.freshSessionRetry = false;
    this.matches = new MatchBook();
    this.views = new ViewBook(this.cfgPlan);
    this.catalogue = {sports: new Map()};
    this.verifyReg = new VerifyRegistry();
    this.busy = new Map();                        // kľúč úlohy -> {kind, startedAt} (in-flight dedup, žiadna druhá fronta)
    this.detailHistory = [];                      // posledné detailné voľby pre férové rezervy
    this.laneHistory = [];                        // posledné zvolené lane-y pre férové rezervy (discovery/backfill)
    this.viewRepeats = 0;
    this.lastJunkProbeAt = 0;                     // obmedzenie diagnostických re-sond (<= 1 / 60 s)
    this.lastDetailBudget = null;                 // telemetria poslednej rozpočtovej pracovnej množiny detailov
    this.verifyViewTried = new Set();             // zápasy, pre ktoré už raz skúsil potvrdzujúci pohľad
    this.fails = new Map();                       // zápas -> chyby detailu za sebou; pauza medzi pokusmi rastie
    this.failAt = new Map();
    this.notFoundAt = new Map();                  // zápas -> epoch detailu HTTP 404 (potlačené do čerstvého v2/offer)
    this.discovery = {complete: false, finishedAt: 0, passes: 0, completePasses: 0, repeats: 0, failures: 0,
      pass: null, incompletePauseUntil: 0, capped: 0, malformed: 0, partial: 0, pageExhausted: false};
    this.last = 0;
    this.lastPruneAt = null;                     // prune katalógu najviac raz za 60 s, zdieľané workermi
    this.reqs = 0;
    this.stat = {ok: 0, fail: 0, timeout: 0, requests: 0, lastOk: 0, lastFail: 0, lastStatus: 0, rounds: 0, born: d.now(), err: '', codes: {}};
    this.ops = {discovery: opStat(), view: opStat(), detail: opStat(), verify: opStat()};
    Object.assign(this.ops.detail, {never_picks: 0, repeat_picks: 0, gap_picks: 0, view_covered_repeats: 0});
    this.srlFiltered = 0;
    this.wrongHost = 0; this.pageFail = 0;
    this.exit = null;
  }
  get rate() { return this.adaptive.current; }
  get cap() { return this.rate; }
  get blockedUntil() { return Math.max(this.deniedUntil, this.adaptive.backoff); }
  blocked() { return this.adaptive.paused() || this.d.now() < this.deniedUntil || siteOff(this.d, 'tipsport'); }
  // Prísne ohraničená (max 1) obnova čerstvej karty pri 401 SESSION_DOES_NOT_EXIST tesne po vypršaní
  // predchádzajúcej zdravej relácie (fail-closed: bez nedávneho vypršania, pri poškodenom zázname,
  // pri už spotrebovanom opakovaní pre tú istú expiráciu alebo v 600 s cooldowne vráti false).
  canRetryFreshSession(capturedAt) {
    if (this.lastSessionExpiredAt === null) return false;
    const sinceExpired = capturedAt - this.lastSessionExpiredAt;
    if (!(sinceExpired >= 0 && sinceExpired <= FRESH_SESSION_EXPIRED_WINDOW_SEC)) return false;
    const prev = this.sessionRotationRetry;
    if (!prev) return true;
    if (prev.corrupt) return false;
    if (prev.for_expired_at === this.lastSessionExpiredAt) return false;
    const sinceRetry = capturedAt - prev.used_at;
    return sinceRetry >= FRESH_SESSION_RETRY_COOLDOWN_SEC;
  }
  // Pozadie vlastnej stránky čerpá ten istý rozpočet: main.mjs ho volá z traffic flush.
  observeBackground(rps) { if (this.adaptive.setBackground) this.adaptive.setBackground(rps); }
  // Meraná transportná RTT z transport-timing.mjs pre Littleho zákon súbežnosti workerov.
  recordRtt(sec) {
    if (!Number.isFinite(sec) || sec <= 0 || sec > 30) return;
    this.rttSec = this.rttSec ? 0.8 * this.rttSec + 0.2 * sec : sec;
  }
  // Súbežnosť workerov pod jediným AdaptiveRate/CDP permitom: explicitné tipsport_workers platí presne,
  // pri centrálnom workers=1 škáluje ohraničene do 4, aby RTT + JSON nebrzdili utilization pod 0,8.
  targetWorkers() {
    if (this.explicitWorkers !== null) return this.explicitWorkers;
    const rps = Math.max(0, this.adaptive.effective());
    const rtt = Math.max(0.25, Math.min(5.0, this.rttSec || 0.35));
    return Math.max(this.minWorkers, Math.min(4, Math.ceil(rps * rtt * 2.0)));
  }
  // Bežný zberný upload zaradí položku synchrónne do fronty bez čakania na HTTP flush brány
  // (C4 verify ostáva prísne na await uploadVerified; /__surebet_blocked ostáva na await upload).
  enqueueUpload(item) {
    try {
      const p = this.d.upload(item);
      if (p && typeof p.catch === 'function') p.catch(() => {});
    } catch (_) {}
  }

  // Obálka odozvy: body nesie request_started_at aj rozsah požiadavky (brána top-level kľúče položky zahodí),
  // data je surová odpoveď bez orezania. captured_at je epochový čas prijatia odpovede (sekundy).
  item(url, kind, scope, payload, data, startedAt, capturedAt) {
    return {url, captured_at: capturedAt, data,
      body: JSON.stringify({schema: ENVELOPE_SCHEMA, request_started_at: startedAt, captured_at: capturedAt,
        kind, scope, payload: payload ?? null})};
  }

  // Jediná cesta požiadavky: pace cez zdieľaný AdaptiveRate, potom fetch v stránke.
  // kind pre alokáciu tempa: 'discovery' (zoznam/pohľad) alebo 'refresh' (detail/verify).
  async fetchRaw(path, body, kind, maxLen, op) {
    op.attempts++;
    // networkPaced: povolenie vystavuje sieťová vrstva automatu (jediný pace bod vrátane pozadia stránky);
    // vlastné čakanie sa preskočí, learning pre vlastné požiadavky ostáva v observe().
    if (!this.d.networkPaced && !await this.adaptive.pace(() => this.blocked())) return {outcome: 'no_request'};
    if (this.blocked()) return {outcome: 'no_request'};
    let startedAt = this.d.now();
    const attempt = coopAttempt(this);
    op.starts++;
    this.reqs++;
    const observe = (outcome, retry = 0) => this.adaptive.observe(startedAt, outcome, kind, !!this.refreshPressure, retry);
    let r;
    try {
      // Runtime.evaluate už prenáša objekt hodnotou; ďalšia JSON obálka by znova escapovala celé telo.
      r = await this.d.evalAsync(fetchExpression(path, body, 'tipsport.sk', maxLen));
      if ((!Number.isInteger(r?.s) && r?.s !== 'redirect' && r?.s !== 'challenge') ||
          (r.s === 200 && typeof r.t !== 'string')) throw Error('Neplatná odpoveď CDP');
    }
    catch (e) {
      if (attempt?.unsent) return {outcome: 'no_request'};
      // Zastavený/zrušený CDP permit pri pauze alebo zákaze nie je strata karty ani chyba zdroja.
      if (this.adaptive.paused() || this.blocked()) return {outcome: 'no_request', startedAt, capturedAt: this.d.now()};
      if (e?.code !== 'CDP_NOT_SENT') observe('transient');
      this.stat.timeout++; this.stat.lastFail = this.d.now(); this.stat.lastStatus = -1; this.pageFail++;
      op.timeout++; opNote(op, (this.d.now() - startedAt) * 1000);
      return {outcome: 'transport', startedAt};
    } finally { attempt?.close(); }
    const capturedAt = this.d.now();
    if (r.s === 0 && attempt?.unsent) return {outcome: 'no_request'};
    if (r.s === 0 && (this.adaptive.paused() || this.blocked())) return {outcome: 'no_request', startedAt, capturedAt};
    opNote(op, (capturedAt - startedAt) * 1000);
    this.last = capturedAt;
    this.stat.lastStatus = r.s;
    op.completions++;
    if (r.s === -2) { this.wrongHost++; return {outcome: 'wrong_host', startedAt, capturedAt}; }
    this.stat.requests++;             // požiadavka skutočne odišla zo stránky (network-admitted, split telemetria)
    if (r.s === -3) {
      observe('invalid'); this.stat.fail++;
      op.invalid++;
      return {outcome: 'too_big', startedAt, capturedAt, status: r.s};
    }
    const retry = retryAfter(r.retry, capturedAt);
    let evidence = r.s === 'challenge' ? {signal: 'cf_mitigated', http_status: r.http_status} : null;
    let data;
    if (r.s === 200) {
      try { data = JSON.parse(r.t); }
      catch (_) {
        if (looksHtml(r.t)) {
          evidence = {signal: 'html_instead_of_json', http_status: 200};
          r.s = 'challenge';
        }
      }
    }
    const operation = Object.keys(this.ops).find(key => this.ops[key] === op) ?? 'unknown';
    // Relácia, ktorá už vracala dáta, vypršala: nie je to zákaz – epizóda končí a main.mjs otvorí novú
    // izolovanú kartu /kurzy. Pri úvodnom 401 SESSION_DOES_NOT_EXIST na čerstvej karte bezprostredne po
    // vypršaní platnej relácie (krátka propagácia/reštart session storu) smie prebehnúť NAJVIAC 1 čistá
    // obnova karty (strážená trvalým session_rotation_retry + 600 s cooldownom). Studený štart bez nedávneho
    // vypršania, 2. po sebe idúce 401 aj každý iný 401/403/407/429/challenge padajú okamžite do zákazu nižšie.
    if (r.s === 401 && r.error_code === 'SESSION_DOES_NOT_EXIST') {
      if (this.stat.ok > 0) {
        const alreadyExiting = this.exit === 'session';
        this.exit = 'session';
        if (!alreadyExiting) {
          this.lastSessionExpiredAt = capturedAt;
          this.d.save?.({last_session_expired: {received_at: capturedAt, operation, ...(r.cf_ray ? {cf_ray: r.cf_ray} : {})}});
        }
        op.fail++; op.codes['HTTP 401'] = (op.codes['HTTP 401'] || 0) + 1;
        return {outcome: 'session_expired', startedAt, capturedAt, status: r.s};
      }
      const inFlightSameSession = this.exit === 'session'
        && this.sessionRotationRetry && !this.sessionRotationRetry.corrupt
        && startedAt <= this.sessionRotationRetry.used_at;
      if (inFlightSameSession) {
        op.fail++; op.codes['HTTP 401'] = (op.codes['HTTP 401'] || 0) + 1;
        return {outcome: 'session_expired', startedAt, capturedAt, status: r.s, freshRetry: true};
      }
      if (this.canRetryFreshSession(capturedAt)) {
        this.exit = 'session';
        this.freshSessionRetry = true;
        this.sessionRotationRetry = {for_expired_at: this.lastSessionExpiredAt, used_at: capturedAt};
        this.d.save?.({session_rotation_retry: {
          for_expired_at: this.lastSessionExpiredAt, used_at: capturedAt, operation,
          ...(r.cf_ray ? {cf_ray: r.cf_ray} : {}),
        }});
        op.fail++; op.codes['HTTP 401'] = (op.codes['HTTP 401'] || 0) + 1;
        return {outcome: 'session_expired', startedAt, capturedAt, status: r.s, freshRetry: true};
      }
    }
    // Explicitný aplikačný limit (429 + API_RATE_LIMIT_REACHED): rešpektuje sa pauzou (Retry-After, najmenej
    // 60 s – server posiela 0) a naučeným nižším stropom tempa, bez zastavenia zdroja. Odpoveď na požiadavku
    // odoslanú ešte pred posledným limitom je ten istý nárazový stav (súbežný worker), nepočíta sa znova.
    // Tretí limit za hodinu = tempo sa nedá udržať -> štandardný zákaz nižšie (operátor obnoví).
    if (r.s === 429 && r.error_code === 'API_RATE_LIMIT_REACHED') {
      this.rateLimits = this.rateLimits.filter(t => capturedAt - t < 3600);
      const known = this.rateLimits.length && startedAt <= this.rateLimits.at(-1);
      if (!known) this.rateLimits.push(capturedAt);
      this.d.save?.({rate_limits: this.rateLimits.slice()});
      if (known || this.rateLimits.length < 3) {
        // Aj súbežná (known) 429 počas aktívnej pauzy môže predĺžiť backoff podľa dlhšieho Retry-After;
        // AdaptiveRate.rateLimited() počas paused() nikdy druhýkrát nereže current/limit/strikes.
        if (!known || this.adaptive.paused()) this.adaptive.rateLimited(startedAt, kind, Math.max(60, retry));
        this.stat.fail++; this.stat.lastFail = capturedAt; this.stat.err = 'HTTP 429 API_RATE_LIMIT_REACHED';
        this.stat.codes['HTTP 429'] = (this.stat.codes['HTTP 429'] || 0) + 1;
        op.fail++; op.codes['HTTP 429'] = (op.codes['HTTP 429'] || 0) + 1;
        return {outcome: 'rate_limited', startedAt, capturedAt, status: r.s, retry};
      }
    }
    if (restrictedStatus(r.s) || r.s === 'redirect') {
      this.deniedUntil = Math.max(this.deniedUntil, capturedAt + Math.max(1800, retry));
      this.adaptive.restrict(startedAt, kind, Math.max(0.2, this.rate * 0.75), this.deniedUntil);
      // Ukladaj dôkaz vedľa zákazu, nie telo, query, proxy ani autorizačné hlavičky.
      this.d.save?.({last_denial: {received_at: capturedAt, operation,
        method: body ? 'POST' : 'GET', path: path.split('?')[0], status: r.s,
        retry_after_sec: r.retry ? retry : null,
        ...(r.http_status === undefined ? {} : {http_status: r.http_status, content_type: r.content_type,
          request_started_at: startedAt, ...(r.cf_ray ? {cf_ray: r.cf_ray} : {}), ...(r.error_code ? {error_code: r.error_code} : {})}), ...evidence}});
      await this.d.upload({url: TIPSPORT_ORIGIN + '/__surebet_blocked', body: null, data: {status: r.s, until: this.deniedUntil * 1000}});
      op.denied++;
      return {outcome: 'denied', startedAt, capturedAt, status: r.s};
    }
    if (r.s !== 200) {
      observe(statusOf(r.s), retry);
      this.stat.fail++; this.stat.lastFail = capturedAt; this.stat.err = 'HTTP ' + r.s;
      this.stat.codes['HTTP ' + r.s] = (this.stat.codes['HTTP ' + r.s] || 0) + 1;
      op.fail++; op.codes['HTTP ' + r.s] = (op.codes['HTTP ' + r.s] || 0) + 1;
      if (r.s === 0) this.pageFail++;
      return {outcome: 'http_error', startedAt, capturedAt, status: r.s, retry};
    }
    if (this.blocked()) return {outcome: 'no_request', startedAt, capturedAt};
    if (!data || typeof data !== 'object') {
      observe('invalid'); this.stat.fail++;
      op.invalid++;
      return {outcome: 'invalid', startedAt, capturedAt, status: r.s};
    }
    if (attempt) {
      if (!(Number.isFinite(attempt.at) && startedAt <= attempt.at && attempt.at <= capturedAt))
        return {outcome: 'no_request'};
      startedAt = attempt.at;
    }
    observe('ok'); this.stat.ok++; this.stat.lastOk = capturedAt; this.pageFail = 0;
    const bytes = Buffer.byteLength(r.t, 'utf8');
    op.ok++; op.bytes += bytes;
    return {outcome: 'ok', startedAt, capturedAt, status: r.s, data, bytes};
  }

  // Sken odpovede voči čakajúcim verify riadkom; vráti zoznamy na potvrdenie/zamietnutie.
  // startedAt = kedy odpoveď začala (request_started_at); riadok vyhodnotí len odpoveď začatá po registrácii.
  scanVerify(source, kind, startedAt = null) {
    const out = {confirmed: [], negative: [], fixtures: new Set()};
    const pending = this.verifyReg.pendingFixtures();
    if (!pending.size) return out;
    // Uchovaj všetky výskyty v rôznych záložkách: protichodné ceny nedávajú verdikt.
    const byId = new Map();
    if (kind === 'list') for (const m of source.matches) {
      if (!pending.has(m.id)) continue;
      if (!byId.has(m.id)) byId.set(m.id, []);
      byId.get(m.id).push(m);
    }
    for (const [fixtureId, rows] of pending) {
      const evidence = kind === 'list' ? byId.get(fixtureId) : source;
      if (!evidence || (kind === 'detail' && source.id !== fixtureId)) continue;
      const oppIds = [...new Set(rows.flatMap(r => r.selectionIds))];
      const eventIds = [...new Set(rows.flatMap(r => r.marketIds))];
      if (!oppIds.length && !eventIds.length) continue;
      const scan = scanForConfirmation(evidence, kind, fixtureId, oppIds, eventIds, this.d.now());
      if (!scan.found) {
        // bez verdiktu by verify lane opakoval detail každým krokom až do lehoty brány
        if (scan.notPrematch) for (const row of rows) {
          if (startedAt === null || startedAt >= row.registeredAt) out.negative.push({row, error: 'fixture_not_prematch'});
        }
        continue;
      }
      out.fixtures.add(fixtureId);
      const ev = this.verifyReg.evaluate(scan, rows, this.d.now(), startedAt);
      out.confirmed.push(...ev.confirmed);
      out.negative.push(...ev.negative);
    }
    return out;
  }

  // Rozhodnutie o ceste uploadu a reportovaní verify riadkov pre jednu úspešnú odpoveď.
  // Úspech sa hlási až po PRIJATÍ snímky bránou (`uploadVerified`); lehota sa prehodnocuje po awaite,
  // takže riadok, ktorému medzitým vypršala, dostane `deadline_exceeded`, nie úspech.
  async settleVerify(scanResult, makeItem) {
    const now = this.d.now();
    const confirmed = scanResult.confirmed.filter(row => now < row.deadlineAt);
    const negative = scanResult.negative.filter(({row}) => now < row.deadlineAt);
    if (!confirmed.length && !negative.length) return false;
    // Optimisticky vyňaté pred awaitmi: súbežná odpoveď iného workera ten istý riadok nespracuje dvakrát.
    this.verifyReg.remove([...confirmed, ...negative.map(x => x.row)]);
    this.ops.verify.attempts++;
    const report = async (row, ok, error) => {
      try { await this.d.verifyResult(row.requestId, ok, error); } catch (_) {}
    };
    let ack = false;
    if (typeof this.d.uploadVerified === 'function') {
      try { ack = await this.d.uploadVerified(makeItem()) === true; } catch (_) { ack = false; }
    }
    const after = this.d.now();
    for (const row of confirmed) {
      if (after >= row.deadlineAt) { await report(row, false, 'deadline_exceeded'); this.verifyReg.stats.failed++; }
      else if (ack) { await report(row, true); this.verifyReg.stats.confirmed++; }
      else { await report(row, false, 'upload_rejected'); this.verifyReg.stats.failed++; }
    }
    for (const {row, error} of negative) {
      await report(row, false, after >= row.deadlineAt ? 'deadline_exceeded' : error);
      this.verifyReg.stats.failed++;
    }
    this.ops.verify.completions++;
    // Položka už prešla priamym kanálom (bez ohľadu na ACK): bežná fronta by ju poslala znova – duplicita.
    // Pri zamietnutom ACK ju nenahradzujeme staršou kópiou z fronty; rutinnú hodnotu zozbiera ďalšia obnova.
    return true;
  }

  // ---- vrstvy -----------------------------------------------------------------

  async runDiscovery() {
    const now = this.d.now();
    const D = this.discovery;
    if (!D.pass) {
      D.pass = {page: 1, seenIds: new Set(), seenBySport: new Map(), seenSports: new Set(), declared: new Map(), startedAt: now};
      D.passes++;
    }
    const pass = D.pass;
    const body = listBody({limit: 3000, page: pass.page});
    const op = this.ops.discovery;
    const r = await this.fetchRaw(LIST_PATH, body, 'discovery', 4e7, op);
    if (r.outcome !== 'ok') {
      // Neúspech stránky = pass končí neúplný; nikdy sa neoznačí za kompletný. Ďalší pass začína od prvej stránky.
      if (r.outcome !== 'no_request') { D.failures++; this.abortPass(now); }
      return r;
    }
    if (!Array.isArray(r.data.offerSuperSports)) {
      op.invalid++;
      D.failures++;
      this.abortPass(now);
      return {...r, outcome: 'invalid'};
    }
    const scan = listScan(r.data);
    const isContinuation = pass.page > 1;
    const fresh = scan.matches.filter(m => !pass.seenIds.has(m.id));
    for (const m of scan.matches) {
      pass.seenIds.add(m.id);
      let set = pass.seenBySport.get(m.sportId);
      if (!set) pass.seenBySport.set(m.sportId, set = new Set());
      set.add(m.id);
    }
    for (const [sid, s] of scan.sports) {
      pass.seenSports.add(sid);
      if (s.declaredTotal !== null) pass.declared.set(sid, Math.max(pass.declared.get(sid) || 0, s.declaredTotal));
    }
    op.rows += scan.matches.length;
    op.cells += scan.cells;
    op.open_cells += scan.openCells;
    const repeated = isContinuation && fresh.length === 0 && scan.matches.length > 0;
    const emptyPage = isContinuation && scan.matches.length === 0;
    // Stránkovacie metadáta musia byť prítomné a `nextPage` boolean; poškodené metadáta nezakladajú
    // úplnosť ani špekulatívny ďalší request. Chýbajúca množina = neznámy rozsah, nie úplný pass.
    const pgRaw = r.data.pagination;
    const pgPresent = !!pgRaw && typeof pgRaw === 'object' && 'nextPage' in pgRaw;
    const nextPage = pgPresent ? pgRaw.nextPage : undefined;
    const malformed = pgPresent && typeof nextPage !== 'boolean';
    const makeItem = () => this.item(TIPSPORT_ORIGIN + LIST_PATH, 'discovery',
      {op: 'v2/offer', type: null, id: null, page: pass.page, limit: 3000, continuation: isContinuation},
      body, r.data, r.startedAt, r.capturedAt);
    // verify scan (zoznam nie je autoritatívna absencia, ale pozitívna zhoda potvrdí)
    const vs = this.scanVerify(scan, 'list', r.startedAt);
    const settled = await this.settleVerify(vs, makeItem);
    if (!settled) this.enqueueUpload(makeItem());
    // katalóg a registry zápasov (čiastková stránka nikdy nekompletuje pass)
    const ing = ingestList(scan, r.capturedAt, this.matches, this.views, this.catalogue, {complete: false});
    for (const id of ing.seenIds) this.notFoundAt.delete(id);
    this.srlFiltered += ing.stats.srl;
    // rozhodnutie o pokračovaní passu
    if (repeated) {
      // Server `page` ignoruje alebo stránka nič nepriniesla: pass je neúplný, ďalšie stránky sa neziaťujú.
      D.repeats++;
      this.abortPass(now, this.cfgPlan.discoverySec);
      return {...r, repeated: true};
    }
    if (emptyPage) {
      this.abortPass(now, this.cfgPlan.discoverySec);
      return {...r, emptyPage: true};
    }
    if (malformed) {
      D.malformed++;
      this.abortPass(now, this.cfgPlan.discoverySec);
      return {...r, malformed: true};
    }
    const pageExhausted = pgPresent && nextPage === false;
    if (!pageExhausted) {
      if (pgPresent) {                               // nextPage === true: pokračuj stránkou
        if (pass.page >= PAGE_SAFETY_LIMIT) { D.capped++; this.abortPass(now, this.cfgPlan.discoverySec); return {...r, capped: true}; }
        pass.page++;
        return {...r, more: true};
      }
      // bez metadát sa ďalšia stránka nežiada (špekulatívne); úplnosť len cez deklarované počty
      D.pageExhausted = false;
      if (!this.declaredComplete(pass)) { D.partial++; this.abortPass(now, this.cfgPlan.discoverySec); return {...r, partial: true}; }
    } else {
      D.pageExhausted = true;
      // stránkovanie vyčerpané NIE JE globálna úplnosť: musí sedieť deklarovaný počet na každý videný šport
      if (!this.declaredComplete(pass)) { D.partial++; this.abortPass(now, this.cfgPlan.discoverySec); return {...r, partial: true}; }
    }
    // globálne úplný pass: stránkovanie vyčerpané AJ počty na šport sedia
    D.complete = true;
    D.completePasses++;
    reconcileViews(this.views, r.capturedAt);
    D.finishedAt = r.capturedAt;
    // Neúplne videný šport sa nevyhlasuje za neprítomný; absenciu značíme len pre zastúpené športy.
    for (const m of this.matches.all()) {
      if (!pass.seenIds.has(m.id) && (m.listAt || 0) < pass.startedAt && pass.seenSports.has(m.sportId))
        this.matches.observe(m.id, {absent: true}, r.capturedAt);
    }
    D.pass = null;
    return {...r, passComplete: true};
  }

  // Neúplný pass: nikdy nemaže zápasy; ďalší pokus sa odloží o pauzu.
  abortPass(now, pauseSec = Math.min(120, this.cfgPlan.discoverySec)) {
    this.discovery.pass = null;
    this.discovery.complete = false;
    this.discovery.incompletePauseUntil = now + pauseSec;
  }

  // Globálna úplnosť: každý VIDENÝ šport musí mať deklarovaný počet a byť naplnený (športy bez počtu
  // alebo bez riadkov úplnosť nezakladajú), a žiadny predtým známy šport nesmie chýbať.
  declaredComplete(pass) {
    if (!pass.seenSports.size) return false;
    for (const sid of pass.seenSports) {
      const total = pass.declared.get(sid);
      if (total === undefined || total === null) return false;
      if ((pass.seenBySport.get(sid)?.size || 0) < total) return false;
    }
    for (const sid of this.catalogue.sports.keys()) if (!pass.seenSports.has(sid)) return false;
    return true;
  }

  async runView(view, sportIds) {
    const now = this.d.now();
    this.views.begin(view, now);
    const body = viewBody(view, sportIds);
    const op = this.ops.view;
    const r = await this.fetchRaw(VIEW_PATH, body, 'discovery', 4e7, op);
    if (r.outcome !== 'ok') {
      // Blokácia (401/403/429/challenge) je vlastná diagnóza; 4xx inak = pohľad nepodporovaný; zvyšok transport.
      // Aplikačný limit tempa nie je vlastnosť pohľadu: pohľad je len dočasne nedostupný, nie dlhodobo suspendovaný.
      if (r.outcome === 'denied' || (r.outcome !== 'rate_limited' && restrictedStatus(r.status))) this.views.finish(view, 'suspended', now);
      else if (r.outcome === 'http_error' && r.status >= 400 && r.status < 500) this.views.finish(view, 'http4xx', now);
      else if (r.outcome !== 'no_request') this.views.finish(view, 'unavailable', now);
      return r;
    }
    if (!Array.isArray(r.data.offerSuperSports)) {
      op.invalid++;
      this.views.finish(view, 'unparseable', now);
      return {...r, outcome: 'invalid'};
    }
    const scan = listScan(r.data);
    // výnos sa počíta len z riadkov žiadaného pohľadu; server môže pridať predvolené záložky iného pohľadu
    let rows = 0, cells = 0, openCells = 0;
    const covered = new Set();
    let hasRequested = false;
    for (const m of scan.matches) {
      if (m.view !== view) continue;
      hasRequested = true;
      rows += m.rows.length || (m.cells.length ? 1 : 0);
      cells += m.cells.length;
      openCells += m.cells.filter(c => c.open).length;
      covered.add(m.id);
    }
    // odpoveď má riadky, ale žiadnu žiadanú záložku = zmenená štruktúra, nie prázdna ponuka
    const shapeMissing = scan.matches.length > 0 && !hasRequested;
    op.rows += rows;
    op.cells += cells;
    op.open_cells += openCells;
    const vrec = this.views.finish(view, 'ok', r.capturedAt, {rows, cells, openCells, shapeMissing});
    vrec.coveredMatches = covered;
    // Presné natívne ID potvrdené v TOMTO pohľade: plánovač z nich vie smerovať čakajúce/plánované
    // overenie na tento pohľad (rýchlejší fragment) namiesto detailu. Cudzie záložky odpovede sa ignorujú.
    if (typeof this.views.recordTargets === 'function') {
      const entries = [];
      for (const m of scan.matches) {
        if (m.view !== view) continue;
        for (const row of m.rows) for (const c of (row && row.oppsTab) || []) {
          if (!c || typeof c !== 'object') continue;
          const oppId = num(c.id), eventId = num(c.eventId);
          if (oppId === null && eventId === null) continue;
          entries.push({fixtureId: m.id, eventId, oppId});
        }
      }
      if (entries.length) this.views.recordTargets(view, r.capturedAt, entries);
    }
    const makeItem = () => this.item(TIPSPORT_ORIGIN + VIEW_PATH, 'view',
      {op: 'v3/offer', match_view: view, super_sport_ids: sportIds.map(Number)},
      body, r.data, r.startedAt, r.capturedAt);
    const vs = this.scanVerify(scan, 'list', r.startedAt);
    const settled = await this.settleVerify(vs, makeItem);
    if (!settled) this.enqueueUpload(makeItem());
    // zápasy z odpovede sú platné katalógové pozorovania (štart, url, počet tabuliek) – deklarácie ani zrušenie 404 absencie nie
    ingestList(scan, r.capturedAt, this.matches, this.views, {sports: new Map()}, {complete: false, resetAbsent: false});
    return r;
  }

  async runDetail(fixtureId) {
    const now = this.d.now();
    const id = String(fixtureId);
    const op = this.ops.detail;
    const r = await this.fetchRaw(detailPath(id), null, 'refresh', 6e6, op);
    if (r.outcome !== 'ok') {
      if (r.outcome === 'http_error' && r.status === 404) {
        // Zápas server nemá: definitívna záporná odpoveď pre čakajúce verify riadky – ale len tie,
        // ktorých registrácia predchádzala ZAČIATKU tejto odpovede (opakovaný starý 404 nesmie tvoriť verdikt).
        const pending = this.verifyReg.pendingFixtures().get(id) || [];
        const fresh = pending.filter(row => typeof r.startedAt === 'number' && r.startedAt >= row.registeredAt);
        for (const row of fresh) {
          if (now < row.deadlineAt) {
            try { await this.d.verifyResult(row.requestId, false, 'fixture_not_found'); } catch (_) {}
            this.verifyReg.stats.failed++;
          }
        }
        this.verifyReg.remove(fresh);
        // Zastav 404 opakovaciu slučku (aj pre wanted-only ID): zápas sa znova naplánuje až po tom,
        // čo ho čerstvý v2/offer zoznam opätovne pozoruje (404 ostáva v ops.detail.codes a telemetrii).
        const m404 = this.matches.get(id);
        if (m404) m404.absent = true;
        this.notFoundAt.set(id, r.capturedAt ?? now);
      }
      if (r.outcome !== 'no_request' && r.outcome !== 'denied') {
        this.fails.set(id, Math.min(8, (this.fails.get(id) || 0) + 1));
        this.failAt.set(id, now);
        const m = this.matches.get(id);
        if (m) m.detailBackoffUntil = now + Math.min(900, 5 * 2 ** (this.fails.get(id) || 1));
      }
      return r;
    }
    const scan = detailScan(r.data);
    if (!scan || scan.id !== id || !Array.isArray((r.data.match || {}).eventTables)) {
      op.invalid++;
      this.fails.set(id, Math.min(8, (this.fails.get(id) || 0) + 1));
      this.failAt.set(id, now);
      const m = this.matches.get(id);
      if (m) m.detailBackoffUntil = now + Math.min(900, 5 * 2 ** (this.fails.get(id) || 1));
      return {...r, outcome: 'invalid'};
    }
    this.notFoundAt.delete(id);
    const m = this.matches.get(id);
    if (m) m.absent = false;
    if (scan.completeTables) {
      this.fails.delete(id); this.failAt.delete(id);
      if (m) m.detailBackoffUntil = 0;
    } else {
      // Fragment odošli na presné potvrdenia, nie ako obnovenie celého detailu.
      this.fails.set(id, Math.min(8, (this.fails.get(id) || 0) + 1));
      this.failAt.set(id, now);
      if (m) m.detailBackoffUntil = now + Math.min(900, 5 * 2 ** this.fails.get(id));
    }
    op.rows += scan.tables;
    op.cells += scan.cells.length;
    let detailCells = 0;
    for (const c of scan.cells) if (c.open) detailCells++;
    op.open_cells += detailCells;
    const makeItem = () => this.item(TIPSPORT_ORIGIN + detailPath(id).split('?')[0], 'detail',
      {op: 'v3/matches', match_id: id}, null, r.data, r.startedAt, r.capturedAt);
    const vs = this.scanVerify(scan, 'detail', r.startedAt);
    const settled = await this.settleVerify(vs, makeItem);
    if (!settled) this.enqueueUpload(makeItem());
    ingestDetail(scan, r.capturedAt, this.matches, detailCells);
    return r;
  }

  // Splatnosť detailu pre verify zápas: backoff sa rešpektuje, ale deadline má prednosť pred vekom.
  detailBackoffOk(id, now) {
    const m = this.matches.get(id);
    const until = m ? (m.detailBackoffUntil || 0) : 0;
    const fails = this.fails.get(id) || 0;
    const wait = fails ? Math.min(900, 5 * 2 ** fails) : 0;
    const local = now - (this.failAt.get(id) ?? 0) >= wait;
    return until <= now && local;
  }

  verifyRows() {
    const v = (this.d.verify && this.d.verify()) || {};
    return Array.isArray(v.by_site && v.by_site.tipsport) ? v.by_site.tipsport : [];
  }

  // Jeden plánovací krok: vyberie najdôležitejšiu splatnú prácu a počká na jej dokončenie.
  // Súbežnosť je len počet voliteľov step() naraz (run() ich drží podľa `workers`); zdieľaný
  // AdaptiveRate tempuje každú požiadavku zvlášť, takže súbežnosť rozpočet nenásobí.
  async step() {
    const now = this.d.now();
    try {
      this.verifyReg.sync(this.verifyRows(), now);
      // vypršané riadky uprace bez reportu (timeout vlastní brána; duplicitný report by len zbytočne rezal)
      const expired = this.verifyReg.expired(now);
      if (expired.length) { this.verifyReg.remove(expired); this.verifyReg.stats.expired += expired.length; }
      if (this.blocked()) return false;

      const pending = this.verifyReg.pendingFixtures();
      for (const fid of this.verifyViewTried) if (!pending.has(fid)) this.verifyViewTried.delete(fid);

      // verify kandidáti (deadline najskôr) + presné požadované ID pre smerovanie na pohľad
      const verifyDue = [...pending.entries()]
        .map(([fid, rows]) => ({fid, deadline: Math.min(...rows.map(r => r.deadlineAt)),
          registeredAt: Math.min(...rows.map(r => r.registeredAt || 0))}))
        .sort((a, b) => a.deadline - b.deadline)
        .filter(({fid}) => !this.busy.has('detail:' + fid) && this.detailBackoffOk(fid, now));
      const verifyTargets = new Map();
      for (const {fid, registeredAt} of verifyDue) {
        const rows = pending.get(fid);
        verifyTargets.set(fid, {opps: new Set(rows.flatMap(r => r.selectionIds)),
          events: new Set(rows.flatMap(r => r.marketIds)), registeredAt});
      }

      const plan = this.d.plan && this.d.plan();
      const effRps = this.adaptive.effective();
      const work = planNext({
        now, matches: this.matches, views: this.views,
        discovery: {complete: this.discovery.complete, finishedAt: this.discovery.finishedAt,
          incompletePauseUntil: this.discovery.incompletePauseUntil},
        verifyFixtureIds: new Set(pending.keys()), verifyTargets, plan, cfg: this.cfgPlan,
        notFoundIds: this.notFoundAt,
        budgetRps: effRps > 0 ? effRps : null,
      });
      this.lastDetailBudget = work.detailBudget || null;
      // Živý signál dopytu pre AdaptiveRate: nečakaj 20 s na state() heartbeat; aj odložené detaily mimo
      // pracovného rozpočtu sú skutočný dopyt (ak upstream dovolí vyššie tempo, set sa automaticky rozšíri).
      this.refreshPressure = work.detailJobs.length > 0 || (work.detailBudget ? work.detailBudget.deferred > 0 : false);

      // in-flight pohľad pokrývajúci čakajúci exact: neposielať duplicitný detail pre tie isté zápasy
      const verifyIds = new Set(verifyDue.map(x => x.fid));
      const busyCover = new Set();
      for (const vj of work.viewJobs) if (this.busy.has('view:' + vj.view)) for (const fid of vj.verify) if (verifyIds.has(fid)) busyCover.add(fid);
      const wantView = new Set(verifyDue.map(x => x.fid).filter(fid => !this.verifyViewTried.has(fid) && !busyCover.has(fid)));
      // preferuj pohľad, ktorý už po registrácii riadku vrátil presné ID; inak hociktorý pokrývajúci
      const covering = work.viewJobs.filter(vj => !this.busy.has('view:' + vj.view) && vj.verify.some(fid => wantView.has(fid)));
      const freshCover = vj => vj.verify.some(fid => wantView.has(fid)
        && (vj.known.get(String(fid))?.at || 0) >= (verifyTargets.get(fid)?.registeredAt || 0));
      const viewForVerify = covering.find(freshCover) || covering[0];
      // Slabá meraná stopa môže byť prvá v poradí, ale nemá prednosť pred detailom.
      // Posudzuj celý rad, inak nikdy neprídu na rad ani veľké splatné pohľady za ňou.
      let firstView, priorityView;
      for (const job of work.viewJobs) {
        if (this.busy.has('view:' + job.view)) continue;
        firstView ??= job;
        if (job.verify.length || job.unprobed || job.v3due > 0 || job.measured >= 5
            || job.highYieldBulk || (job.junkProbeDue && now - this.lastJunkProbeAt >= 60)) {
          priorityView = job;
          break;
        }
      }
      const detailPick = pickDetail(
        work.detailJobs.filter(j => !this.busy.has('detail:' + j.id) && this.detailBackoffOk(j.id, now)
          && !(this.matches.get(j.id) || {}).absent && !this.notFoundAt.has(j.id) && !busyCover.has(j.id)),
        this.detailHistory, work.shares);
      const discoveryDue = !!(this.discovery.pass || work.discoverJob) && !this.busy.has('discovery');
      const verifyDetailDue = verifyDue.filter(x => !busyCover.has(x.fid));
      const viewDue = detailPick && priorityView ? priorityView : firstView;

      const lane = pickLane({
        verify: verifyDetailDue.length > 0, discovery: discoveryDue,
        view: !!viewDue, viewPriority: !!priorityView, detail: !!detailPick || !!viewForVerify,
      }, this.laneHistory, this.cfgPlan);
      this.laneHistory.push(lane);
      if (this.laneHistory.length > 40) this.laneHistory.shift();

      const execView = vj => this.execute('view:' + vj.view, () => this.runView(vj.view, vj.sportIds), {kind: 'view', view: vj.view});
      const markVerifyView = () => { for (const fid of viewForVerify.verify) if (wantView.has(fid)) this.verifyViewTried.add(fid); };
      if (lane === 'discovery') return await this.execute('discovery', () => this.runDiscovery(), {kind: 'discovery'});
      if (lane === 'verify' && !viewForVerify) {
        if (!verifyDetailDue.length) return false;   // všetky čakajúce exact práve pokrýva in-flight pohľad
        const {fid} = verifyDetailDue[0];
        return await this.execute('detail:' + fid, () => this.runDetail(fid), {kind: 'verify', fixtureId: fid});
      }
      if ((lane === 'verify' || lane === 'view') && viewForVerify) { markVerifyView(); return await execView(viewForVerify); }
      if (lane === 'view' && viewDue) {
        if (viewDue !== firstView) this.blockedHeadSkips = (this.blockedHeadSkips || 0) + 1;
        // Vek pridáva skóre najviac 1, preto trvalý dopyt dokáže úplne vytlačiť staršie pohľady.
        if (viewDue.verify.length || viewDue.unprobed || viewDue.measured || viewDue.highYieldBulk) return await execView(viewDue);
        this.viewRepeats++;
        if (this.viewRepeats % 6 === 0) {
          let oldest;
          let cutoff = now - Math.max(30, this.cfgPlan.viewSec) * this.views.slowFactor;
          for (const job of work.viewJobs) {
            if (job.verify.length || !job.declared.size || !job.openCells) continue;
            const v = this.views.get(job.view);
            if (v.state !== 'active' || v.refreshAt > cutoff || this.busy.has('view:' + job.view)) continue;
            oldest = job;
            cutoff = v.refreshAt;
          }
          if (oldest) {
            if (oldest.junkProbeDue) this.lastJunkProbeAt = now;
            return await execView(oldest);
          }
        }
        if (viewDue.junkProbeDue) this.lastJunkProbeAt = now;
        return await execView(viewDue);
      }
      if (lane === 'detail') {
        if (detailPick) {
          this.detailHistory.push({never: detailPick.never, tier: detailPick.tier, cls: detailPick.cls, far: detailPick.far,
            nativeRepair: !!detailPick.nativeRepair, nativeDebt: !!detailPick.nativeDebt,
            sweep: !!detailPick.sweep, fifo: !!detailPick.fifo});
          if (this.detailHistory.length > 40) this.detailHistory.shift();
          // Telemetria výberu (nie obsahu odpovede): prvé čítanie vs opakovanie, dôkazná medzera
          // štruktúry z manifestu a mŕtva práca view-covered opakovaní – produkčne overiteľné čísla.
          const dt = this.ops.detail;
          dt[detailPick.never ? 'never_picks' : 'repeat_picks'] = (dt[detailPick.never ? 'never_picks' : 'repeat_picks'] || 0) + 1;
          if (detailPick.mk > 0) dt.gap_picks = (dt.gap_picks || 0) + 1;
          if (detailPick.nativeRepair) dt.native_repairs = (dt.native_repairs || 0) + 1;
          if (detailPick.sweep) dt.overdue_picks = (dt.overdue_picks || 0) + 1;
          if (!detailPick.never && detailPick.viewCovered) dt.view_covered_repeats = (dt.view_covered_repeats || 0) + 1;
          return await this.execute('detail:' + detailPick.id, () => this.runDetail(detailPick.id), {kind: 'detail', fixtureId: detailPick.id});
        }
        if (viewForVerify) { markVerifyView(); return await execView(viewForVerify); }
      }
      return false;
    } catch (e) {
      this.stat.err = String(e && e.message || e).slice(0, 80);
      return false;
    } finally {
      this.stat.rounds++;
      const finishedAt = this.d.now();
      if (this.lastPruneAt === null || finishedAt < this.lastPruneAt || finishedAt - this.lastPruneAt >= 60) {
        this.lastPruneAt = finishedAt;
        this.matches.prune(finishedAt);
      }
      for (const m of [this.fails, this.failAt, this.notFoundAt]) while (m.size > 5000) m.delete(m.keys().next().value);
    }
  }

  // In-flight deduplikácia: rovnaký kľúč beží raz; súbežný step() ho nezduplikuje (žiadna druhá fronta –
  // čakajúca práca ostáva v plánovacom rozhodnutí, nie v poradovníku).
  async execute(key, fn, meta) {
    if (this.busy.has(key)) return false;
    this.busy.set(key, {kind: meta.kind, startedAt: this.d.now(), ...meta});
    try {
      await fn();
      return true;
    } catch (e) {
      this.stat.err = String(e && e.message || e).slice(0, 80);
      return false;
    } finally {
      this.busy.delete(key);
    }
  }

  workload() {
    const now = this.d.now();
    let overdue = 0, pending = 0, started = 0;
    for (const m of this.matches.all()) {
      if (m.absent || m.srl) continue;
      const start = num(m.start);
      if (start !== null && start <= now) started++;
      if (start !== null && start - now < -300) continue;
      pending++;
      const target = start !== null ? targetFor(Math.max(0, start - now)) : 1800;
      const age = m.detailAt ? now - m.detailAt : Infinity;
      if (age >= target) overdue++;
    }
    const b = this.lastDetailBudget;
    // Porovnateľný dlh podľa horizontu neskrývame za splatnosť novej fronty.
    if (!b?.overlap) return {pending, overdue, started};
    return {pending, overdue, started, overlap: b.overlap, overlap_overdue: b.overdue, solo_due: b.solo_due};
  }

  state() {
    const n = this.d.now(), ago = t => t ? Math.round(n - t) : -1, s = this.stat;
    const workload = this.workload();
    this.refreshPressure = workload.overdue > 0;
    const opOut = {};
    for (const [k, st] of Object.entries(this.ops)) {
      const {latency: _ring, ...rest} = st;
      opOut[k] = {...rest,
        latency_ms: {p50: opQuantile(st, 0.5), p95: opQuantile(st, 0.95)},
        offered_cells_per_request: st.starts ? +(st.open_cells / st.starts).toFixed(2) : null,
        offered_cells_per_decoded_kib: st.bytes ? +(1024 * st.open_cells / st.bytes).toFixed(3) : null};
    }
    const totals = [...this.catalogue.sports.values()].map(x => x.declaredTotal);
    const declared = totals.length && totals.every(Number.isFinite) ? totals.reduce((a, x) => a + x, 0) : null;
    const sports = {};
    for (const [sid, sp] of this.catalogue.sports) {
      const collected = [...this.matches.all()].filter(m => m.sportId === sid && !m.absent).length;
      sports[sid] = {name: sp.name, declared: sp.declaredTotal, collected};
    }
    return {site: 'tipsport', tab: 'automat', born: ago(s.born), collect: true, rps: +this.rate.toFixed(2), hidden: false, leader: true, lock_other_age: -1,
      adaptive_rate: this.adaptive.snapshot(workload),
      blocked_for: this.blocked() ? Math.max(0, Math.round(this.blockedUntil - n)) : 0,
      hybrid: false, fill: 0,
      rounds: s.rounds, round_start: ago(this.last), round_end: ago(this.last), running: !this.exit, ok: s.ok, fail: s.fail, timeout: s.timeout,
      last_ok: ago(s.lastOk), last_fail: ago(s.lastFail), last_status: s.lastStatus, tick: 0, err: s.err || '', codes: s.codes,
      telemetry: {
        transport: 'page',
        hard_rps: this.hardRps, workers: this.workers, workers_active: this.busy.size,
        ops: opOut,
        coverage: {sports, declared_fixtures: declared, collected_fixtures: this.matches.size,
          absent: [...this.matches.all()].filter(m => m.absent).length,
          not_found_suppressed: this.notFoundAt.size,
          srl_filtered: this.srlFiltered,
          discovery: {complete: this.discovery.complete, passes: this.discovery.passes,
            complete_passes: this.discovery.completePasses, repeats: this.discovery.repeats,
            failures: this.discovery.failures, capped: this.discovery.capped, malformed: this.discovery.malformed,
            partial: this.discovery.partial, page_exhausted: this.discovery.pageExhausted,
            age: ago(this.discovery.finishedAt)}},
        views: this.views.summary(n),
        verify: {...this.verifyReg.stats, pending: this.verifyReg.size},
        // Plánovací signál brány z POSLEDNÉHO známeho plánu (menovatele explicitné): počty zápasov
        // v riadkoch, súčty použiteľných/splatných kľúčov a pokryté pohľady. Bez fragmentu je signál
        // neprítomný (`present:false`) – nula sa nikdy nehlási ako meraná hodnota.
        scheduling: (() => {
          const pl = this.d.plan && this.d.plan();
          const sch = pl && pl.scheduling && pl.scheduling.tipsport;
          if (!sch || typeof sch.rows !== 'object' || !sch.rows) return {present: false};
          let ek = 0, dk = 0, dd = 0, rows = 0;
          for (const r of Object.values(sch.rows)) {
            if (!Array.isArray(r) || r.length < 5) continue;
            rows++; ek += num(r[0]) || 0; dk += num(r[1]) || 0; dd += num(r[4]) || 0;
          }
          return {present: true, age: ago(pl.at), rows, eligible_keys: ek, due_keys: dk, detail_only_due: dd,
            blocked_head_skips: this.blockedHeadSkips || 0,
            views_measured: sch.views && typeof sch.views === 'object' ? Object.keys(sch.views).length : 0};
        })(),
        workload,
        detail_budget: this.lastDetailBudget,
        wire_bytes: null,                          // upstream wire bajty tento transport nemeria; len dekódované v ops[].bytes
      }};
  }

  // Gateway._bounded zahodí nad 16 384 znakov celý stav vrátane tempa. Python pridáva medzery
  // za oddeľovačmi; rátame ich aj v reťazcoch a nechávame rezervu na zápis čísel a značku.
  heartbeat() {
    const state = this.state(), t = state.telemetry;
    const size = value => JSON.stringify(value).replace(/[:,]/g, '$& ').length;
    let excess = size(state) - (16384 - 64);
    if (excess <= 0) return state;
    t.truncated = {};
    excess += 256;
    const trim = (owner, key, label) => {
      if (excess <= 0) return;
      const rows = owner[key], keys = Object.keys(rows);
      if (!keys.length) return;
      // codes sú zdieľané so živými počítadlami; meníme iba odosielanú kópiu.
      if (key === 'codes') owner[key] = {...rows};
      const total = keys.length;
      while (keys.length && excess > 0) {
        const id = keys.pop();
        excess -= size({[id]: rows[id]}) - 2;
        delete owner[key][id];
      }
      t.truncated[label] = total - keys.length;
    };
    trim(t, 'views', 'views');
    trim(t.coverage, 'sports', 'sports');
    for (const [op, stats] of Object.entries(t.ops)) trim(stats, 'codes', `ops.${op}.codes`);
    trim(state, 'codes', 'codes');
    return state;
  }

  async run(stopped) {
    // Férové klesanie: worker 0 hlási stav; každý worker len opakuje step(). Rebrík kariet/pád stránky
    // ukončí celý beh (wrongHost/pageFail), presne ako predtým. Dynamický počet workerov (1..4)
    // sa spúšťa lenivo podľa targetWorkers() a všetky zdieľajú jediný AdaptiveRate a busy mapu.
    // Ukončenie (`stopped() || this.exit`) sa trvalo zablokuje (halting) a zobudí všetkých zaparkovaných
    // workerov, aby prechodný výpadok plánu nezabil workera 0 pri bežiacich/čakajúcich súrodencoch.
    let stateAt = 0;
    let halting = false;
    const waiters = new Map();
    const wakeAll = () => { for (const fn of waiters.values()) fn(); waiters.clear(); };
    const wakeUpTo = limit => {
      for (const [i, fn] of [...waiters]) {
        if (i < limit) { waiters.delete(i); fn(); }
      }
    };
    const halt = () => { halting = true; wakeAll(); };
    const shouldStop = () => {
      if (halting || this.exit || stopped()) { halt(); return true; }
      return false;
    };
    const waitIdle = idx => new Promise(res => {
      if (shouldStop()) { res(); return; }
      waiters.set(idx, res);
    });
    const active = new Set();
    let spawned = 0;
    let ensuring = false;
    const ensureWorkers = () => {
      if (ensuring || halting || this.exit) return;
      ensuring = true;
      try {
        const want = this.targetWorkers();
        this.workers = want;
        wakeUpTo(want);
        while (spawned < want && !halting && !this.exit) {
          const idx = spawned++;
          const p = loop(idx).catch(() => { halt(); }).finally(() => { active.delete(p); if (halting || this.exit) wakeAll(); });
          active.add(p);
        }
      } finally { ensuring = false; }
    };
    const loop = async idx => {
      for (;;) {
        if (shouldStop()) return;
        if (this.wrongHost >= 3 || this.pageFail >= 8) { this.exit = 'page'; halt(); return; }
        const want = this.targetWorkers();
        this.workers = want;
        if (idx === 0) {
          ensureWorkers();
          if (halting) return;
          const n = this.d.now();
          if (n - stateAt >= 20) { stateAt = n; this.enqueueUpload({url: TIPSPORT_ORIGIN + '/__surebet_state', body: null, data: this.heartbeat()}); }
        } else if (idx >= want) {
          await waitIdle(idx);
          if (shouldStop()) return;
          continue;
        }
        if (this.blocked() || !(await this.step())) {
          if (shouldStop()) return;
          await this.d.sleep(500);
        } else if (idx === 0 && !shouldStop()) ensureWorkers();
      }
    };
    ensureWorkers();
    while (active.size) await Promise.all([...active]);
    return this.exit || 'stopped';
  }
}
