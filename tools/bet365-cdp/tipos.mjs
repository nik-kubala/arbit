// Samostatný zberač Tiposu (prematch) – verejná ponuka tipkurz.etipos.sk, NEPRIHLÁSENÁ karta v okne automatu.
// Každú požiadavku vykoná otvorená stránka Tiposu (fetch v jej kontexte), plánuje ich tento program.
// Stránka pri načítaní dostane kľúč relácie a posiela ho v každej svojej požiadavke; program ho číta z jej vlastnej
// prevádzky (d.token()) a používa len v tej istej stránke. Tipos nemá zapnutú reCAPTCHA (recaptchaSiteKey je prázdny,
// overené 11. 11. 2026).
// Zásady: len čítanie ponuky, žiadne prihlásenie, VŽDY len jedna požiadavka naraz, tempo predvolene 5/s (strop 10/s ako Niké,
// "tipos_rps" v config.json), pri 401/403/407/429 (a pri overovacej stránke) zber na 30 min STOJÍ a tempo klesne na 75 %.
// Keď API prestane kľúč prijímať, stránka sa načíta znova;
// po troch takých pokusoch za sebou zber 30 min stojí.
//   zoznam športu: GetWebStandardEvents {CategoryID, From, To, Top: 1000} -> všetky zápasy športu s hlavným trhom v jednej odpovedi
//   detail zápasu: GetWebStandardEventExt {EventID}                        -> všetky trhy zápasu (len spárované zápasy)
// Odpoveď je JSON s poľom ReturnValue (base64, protobuf) – posiela sa na server tak, ako prišla; rozbalí ju server
// (surebet/providers/tipos.py), takže zmena čítania trhov nevyžaduje novú verziu tohto programu.
import {siteOff, looksHtml, reportChallenge} from './plan.mjs';
export const TIPOS_ORIGIN = 'https://tipkurz.etipos.sk';
export const TIPOS_HOME = TIPOS_ORIGIN + '/';
export const API = '/WebServices/Api/SportsBettingService.svc/';
export const SPORTS = {28: 'futbal', 31: 'hokej', 2: 'tenis', 41: 'volejbal'};
export const wcfDate = ms => `/Date(${Math.round(ms)}+0100)/`;        // čas je v ms od 1970 (UTC), „+0100“ je len označenie pásma
// 12. 11. 2026: zoznam športu vie vrátiť aj ďalšie trhy NARAZ, keď sa v požiadavke vymenujú ich čísla (GameIds) – tak ako to robí stránka
// pri filtri trhov. Jedna odpoveď (futbal ~400 kB, hokej ~470 kB, tenis ~80 kB, volejbal ~35 kB) nahradí stovky detailov zápasov.
// Čísla trhov (rovnaké na Tipose aj Synottipe, overené naživo): 19 Zápas, 20 Dvojtip, 21 Stávka bez remízy, 24 Handicap, 25 Celkový počet gólov,
// 27 / 28 góly tímu 1 / 2, 36 Obaja dajú gól, 64 1. polčas, 69 1. polčas - Počet gólov; hokej 100 / 101 / 102 = víťaz / handicap / góly
// vrátane predĺženia; tenis a volejbal 2 Víťaz zápasu, 6 X. set - Víťaz, 9 Sety - Handicap, 197 Celkový počet bodov.
export const GAME_IDS = {28: [19, 20, 21, 24, 25, 27, 28, 36, 64, 69], 31: [19, 20, 24, 25, 100, 101, 102], 2: [2, 6], 41: [2, 6, 9, 197]};
export const listBody = (id, nowMs, hours, full = true) => ({CategoryID: String(id), From: wcfDate(nowMs), To: wcfDate(nowMs + hours * 3600e3), Top: 1000, Skip: 0, IncludeLiveCategories: false,
  ...(full && GAME_IDS[id] ? {GameIds: GAME_IDS[id]} : {})});
// Stránky s týmto systémom ponuky: Tipos a Synottip (rovnaké API aj čísla športov a trhov).
export const SITES = {
  tipos: {site: 'tipos', label: 'Tipos', origin: 'https://tipkurz.etipos.sk', host: 'tipkurz.etipos.sk'},
  synottip: {site: 'synottip', label: 'Synottip', origin: 'https://sport.synottip.sk', host: 'sport.synottip.sk'}};
export const detailBody = id => ({EventID: Number(id), UseLongPolling: false, TimeStamp: 0});
// Naše požiadavky sa od požiadaviek stránky líšia (stránka pýta 50 zápasov a detail s dlhým čakaním) – kľúč sa číta len z jej vlastných.
export const isOurs = b => !!b && (b.Top === 1000 || (b.UseLongPolling === false && 'EventID' in b));
export const tokenOf = postData => {
  try {
    const b = JSON.parse(postData);
    if (isOurs(b) || typeof b.Token !== 'string' || !/^[0-9A-Za-z_-]{16,128}$/.test(b.Token)) return null;
    return {tok: b.Token, lang: Number.isInteger(b.LanguageID) ? b.LanguageID : 17};
  } catch (_) { return null; }
};

export const fetchExpression = (ep, body, host = 'tipkurz.etipos.sk') => `(async () => { try {
  if (!/(^|\\.)${host.replace(/\./g, '\\.')}$/.test(location.hostname)) return JSON.stringify({s: -2, h: location.hostname});
  const r = await fetch(${JSON.stringify(API + ep)}, {method: 'POST', credentials: 'include', signal: AbortSignal.timeout(20000),
    headers: {'Content-Type': 'application/json', 'Accept': 'application/json, text/plain, */*'}, body: ${JSON.stringify(JSON.stringify(body))}});
  if (!r.ok) return JSON.stringify({s: r.status});
  const t = await r.text();
  return t.length > 6e6 ? JSON.stringify({s: -3}) : JSON.stringify({s: 200, t});
} catch (e) { return JSON.stringify({s: 0, e: String(e && e.name || e).slice(0, 40)}); } })()`;

// Počet zápasov v zozname: pole 3 (UnpaginatedEventCount) na vrchu odpovede – ostatné polia sa preskočia.
export function eventCount(b64) {
  try {
    const b = Buffer.from(b64, 'base64');
    let p = 0;
    const vi = () => { let r = 0, s = 1, x; do { x = b[p++]; r += (x & 127) * s; s *= 128; } while (x & 128); return r; };
    while (p < b.length) {
      const tag = vi(), f = Math.floor(tag / 8), w = tag & 7;
      if (w === 0) { const v = vi(); if (f === 3) return v; }
      else if (w === 2) { const len = vi(); p += len; }      // pozor: „p += vi()“ by použilo starú hodnotu p
      else if (w === 5) p += 4;
      else if (w === 1) p += 8;
      else return -1;
    }
    return 0;
  } catch (_) { return -1; }
}

export class TiposCollector {
  // d: {evalAsync(expr) -> text, upload(item), now() s, sleep(ms), plan() -> /api/ingest-wanted, token() -> {tok, lang} | null, say(...), cfg, load(), save(obj)}
  constructor(d) {
    this.d = d;
    this.S = d.site || SITES.tipos;                 // ktorá stránka (Tipos / Synottip); nastavenia majú predponu podľa nej
    const c = d.cfg || {}, k = this.S.site;
    this.rpsMax = Math.min(10, Math.max(0.2, Number(c[k + '_rps']) || 5));
    this.listSec = Math.max(5, Number(c[k + '_list_sec']) || 10);
    this.hours = Math.min(168, Math.max(6, Number(c[k + '_hours']) || 32));
    this.sports = (Array.isArray(c[k + '_sports']) ? c[k + '_sports'] : Object.keys(SPORTS)).map(Number).filter(x => SPORTS[x]);
    // Zoznam športu so všetkými čítanými trhmi naraz (GameIds). false = len hlavný trh ako predtým.
    this.full = c[k + '_full'] !== false;
    // Detaily zápasov: pri plných zoznamoch ich netreba (všetko je v zozname); true ich zapne navyše.
    this.details = c[k + '_details'] === true || !this.full;
    const st = (d.load && d.load()) || {};
    this.cap = Math.min(this.rpsMax, Math.max(0.2, Number(st.cap) || this.rpsMax));
    this.blockedUntil = Number(st.blockedUntil) || 0;
    // tri načítania stránky po sebe skončili odmietnutým kľúčom -> 30 min stáť
    if ((Number(st.denied) || 0) >= 3 && d.now() - (Number(st.deniedAt) || 0) < 900) {
      this.blockedUntil = Math.max(this.blockedUntil, d.now() + 30 * 60);
      d.save && d.save({cap: this.cap, blockedUntil: this.blockedUntil, denied: 0});
      d.say && d.say(this.S.label + ': stránka opakovane odmieta požiadavky – zber 30 min stojí.');
    }
    this.deniedBefore = (Number(st.denied) || 0) < 3 ? (Number(st.denied) || 0) : 0;
    this.last = 0; this.lastStart = 0; this.listAt = new Map(); this.lastDetail = new Map(); this.attempt = new Map();
    this.counts = {}; this.denied = 0; this.noTokenSince = 0;
    this.stat = {ok: 0, fail: 0, timeout: 0, lastOk: 0, lastFail: 0, lastStatus: 0, rounds: 0, born: d.now(), err: '', lists: 0, details: 0};
    this.wrongHost = 0; this.pageFail = 0;
  }
  get rate() { return Math.min(this.cap, this.rpsMax); }
  blocked() { return this.d.now() < this.blockedUntil || siteOff(this.d, this.S.site); }
  get events() { return Object.values(this.counts).reduce((a, b) => a + b, 0); }
  async get(ep, body) {       // jedna požiadavka; volá sa len z jednej slučky, takže nikdy nebežia dve naraz
    if (this.blocked()) return null;
    const t = this.d.token && this.d.token();
    if (!t || !t.tok) return null;
    const w = 1 / this.rate - (this.d.now() - this.lastStart);      // odstup začiatkov požiadaviek; ďalšia ide až po odpovedi na predošlú
    if (w > 0) await this.d.sleep(w * 1000);
    if (this.blocked()) return null;          // zákaz mohol prísť počas čakania (miestny blok, plán)
    this.lastStart = this.d.now();
    let r;
    try { r = JSON.parse(await this.d.evalAsync(fetchExpression(ep, {LanguageID: t.lang || 17, Token: t.tok, ...body}, this.S.host))); }
    catch (e) { this.last = this.d.now(); this.stat.timeout++; this.stat.lastFail = this.d.now(); this.stat.lastStatus = -1; this.pageFail++; return null; }
    this.last = this.d.now();
    this.stat.lastStatus = r.s;
    if (r.s === -2) { this.wrongHost++; return null; }
    if (r.s === 401 || r.s === 403 || r.s === 407 || r.s === 429) {
      this.blockedUntil = this.d.now() + 30 * 60;
      this.cap = Math.max(0.2, this.rate * 0.75);
      this.d.save && this.d.save({cap: this.cap, blockedUntil: this.blockedUntil});
      await this.d.upload({url: this.S.origin + '/__surebet_blocked', body: null, data: {status: r.s, until: this.blockedUntil * 1000}});
      this.d.say && this.d.say(this.S.label + ': HTTP ' + r.s + ' – zber 30 min stojí, potom tempo ' + this.cap.toFixed(2) + '/s');
      return null;
    }
    if (r.s !== 200) { this.stat.fail++; this.stat.lastFail = this.d.now(); if (r.s === 0) this.pageFail++; return null; }
    let j;
    try { j = JSON.parse(r.t); }
    catch (_) { this.stat.fail++; this.stat.lastFail = this.d.now(); if (looksHtml(r.t)) await reportChallenge(this.d, this.S.origin); return null; }
    if (!j || j.Result !== 1 || typeof j.ReturnValue !== 'string' || !j.ReturnValue) {
      // API odpovedalo, ale kľúč neprijalo (relácia vypršala) – nič neskúšať, stránka sa načíta znova a dostane nový
      this.denied++; this.stat.fail++; this.stat.lastFail = this.d.now(); this.stat.err = 'API neprijalo požiadavku (Result ' + (j && j.Result) + ')';
      return null;
    }
    if (this.deniedBefore) { this.deniedBefore = 0; this.d.save && this.d.save({cap: this.cap, blockedUntil: this.blockedUntil, denied: 0}); }
    this.denied = 0; this.stat.ok++; this.stat.lastOk = this.d.now(); this.pageFail = 0; this.stat.err = '';
    return j.ReturnValue;
  }
  async list(id) {
    this.listAt.set(id, this.d.now());
    const rv = await this.get('GetWebStandardEvents', listBody(id, this.d.now() * 1000, this.hours, this.full));
    if (!rv) return null;
    const n = eventCount(rv);
    if (n >= 0) this.counts[id] = n;
    this.stat.lists++;
    // body = čo sme sa pýtali (šport) – server podľa neho rozlišuje súbory jednotlivých športov; kľúč relácie sa neposiela
    await this.d.upload({url: this.S.origin + API + 'GetWebStandardEvents', body: JSON.stringify({CategoryID: String(id)}), data: {ReturnValue: rv}, captured_at: this.d.now()});
    return rv;
  }
  async detail(id) {
    id = String(id);
    this.attempt.set(id, this.d.now());
    const rv = await this.get('GetWebStandardEventExt', detailBody(id));
    if (!rv) return null;
    this.lastDetail.set(id, this.d.now()); this.stat.details++;
    await this.d.upload({url: this.S.origin + API + 'GetWebStandardEventExt', body: JSON.stringify({EventID: Number(id)}), data: {ReturnValue: rv}, captured_at: this.d.now()});
    return rv;
  }
  ids(kind) {
    const p = this.d.plan() || {};
    if (kind === 'hot' && !(Number.isFinite(p.at) && this.d.now() - p.at < 60)) return [];
    const w = p[kind];
    const l = w && w[this.S.site];
    return Array.isArray(l) ? [...new Set(l.map(String))].filter(x => /^\d+$/.test(x)) : [];
  }
  due(id, sec) { const n = this.d.now(); return n - (this.lastDetail.get(id) || 0) >= sec && n - (this.attempt.get(id) || 0) >= 5; }
  // Rovnaké ciele ako zberač Niké: zápasy blízko surebetu každých 6 s, prvých 60 spárovaných (server ich radí od najbližších
  // k surebetu) každých 20 s, ostatné 60 s. Poradie: 1. zoznam športu (každých listSec), 2. horúce, 3. spárované – vždy ten,
  // ktorý najviac mešká voči svojmu cieľu (pri plnom tempe sa tak meškanie rozloží rovnomerne).
  get hotSec() { return 6; }
  goal(i) { return i < 60 ? 20 : 60; }
  next() {
    const n = this.d.now();
    let best = null;
    for (const id of this.sports) { const age = n - (this.listAt.get(id) || 0); if (age >= this.listSec && (!best || age > best[1])) best = [id, age]; }
    if (best) return ['list', best[0]];
    if (!this.details) return null;                 // plné zoznamy: detaily netreba
    const hot = this.ids('hot'), hs = new Set(hot);
    for (const id of hot) if (this.due(id, this.hotSec)) return ['detail', id];
    let pick = null, top = 0;
    this.ids('wanted').forEach((id, i) => {
      if (hs.has(id)) return;
      const g = this.goal(i);
      if (!this.due(id, g)) return;
      const late = (n - (this.lastDetail.get(id) || 0)) / g;
      if (late > top) { top = late; pick = id; }
    });
    return pick ? ['detail', pick] : null;
  }
  async step() {
    const job = this.next();
    if (!job) return false;
    try { if (job[0] === 'list') await this.list(job[1]); else await this.detail(job[1]); }
    catch (e) { this.stat.err = String(e && e.message || e).slice(0, 80); }
    this.stat.rounds++;
    for (const m of [this.lastDetail, this.attempt]) while (m.size > 5000) m.delete(m.keys().next().value);
    return true;
  }
  state() {
    const n = this.d.now(), ago = t => t ? Math.round(n - t) : -1, s = this.stat;
    return {site: this.S.site, tab: 'automat', born: ago(s.born), collect: true, rps: +this.rate.toFixed(2), hidden: false, leader: true, lock_other_age: -1,
      blocked_for: this.blocked() ? Math.max(0, Math.round(this.blockedUntil - n)) : 0, wanted: this.ids('wanted').length, hot: this.ids('hot').length, hybrid: false, fill: 0,
      rounds: s.rounds, round_start: ago(this.last), round_end: ago(this.last), running: true, ok: s.ok, fail: s.fail, timeout: s.timeout,
      last_ok: ago(s.lastOk), last_fail: ago(s.lastFail), last_status: s.lastStatus, tick: 0, err: s.err || ''};
  }
  async run(stopped) {
    let stateAt = 0;
    for (;;) {
      if (stopped()) return 'stopped';
      if (this.wrongHost >= 3 || this.pageFail >= 8) return 'page';
      const n = this.d.now();
      if (this.denied >= 3) {          // kľúč stránky už neplatí -> nové načítanie stránky (a evidencia, koľkokrát po sebe)
        this.d.save && this.d.save({cap: this.cap, blockedUntil: this.blockedUntil, denied: this.deniedBefore + 1, deniedAt: n});
        return 'page';
      }
      if (n - stateAt >= 20) { stateAt = n; try { await this.d.upload({url: this.S.origin + '/__surebet_state', body: null, data: this.state()}); } catch (_) {} }
      const t = this.d.token && this.d.token();
      if (!t || !t.tok) {              // stránka ešte neposlala žiadnu vlastnú požiadavku s kľúčom
        if (!this.noTokenSince) this.noTokenSince = n;
        this.stat.err = 'čakám na kľúč relácie stránky';
        if (n - this.noTokenSince > 90) return 'page';
        await this.d.sleep(500);
        continue;
      }
      this.noTokenSince = 0;
      if (this.blocked() || !(await this.step())) await this.d.sleep(500);
    }
  }
}
