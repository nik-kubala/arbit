// Samostatný zberač Niké (prematch) – rovnaké verejné dáta a rovnaký tvar odosielania ako rozšírenie (extension/inject.js),
// len ho neriadi stránka, ale tento program: každú požiadavku vykoná OTVORENÁ STRÁNKA nike.sk (fetch v jej kontexte),
// takže časovače nebrzdí uspatá karta a beží to aj bez rozšírenia (napr. na počítači, ktorý ide 24/7).
// Katalóg menu si zberač objaví z init-data/portal (ten istý verejný endpoint, ktorý si načítava web); bez neho platí
// záložný zoznam MENUS / `nike_menus` z config.json. Menu sa otáčajú v oknách, aby katalóg nenaťahoval kolo.
// Zásady: len čítanie ponuky, žiadne prihlásenie, tempo so stropom, pri 401/403/407/429 (a pri overovacej stránke) zber na 30 min
// stojí a strop klesne na 75 %.
// Bez siete a bez Chrome sa dá testovať (všetko okolie prichádza cez `d`).
import {siteOff, looksHtml, reportChallenge} from './plan.mjs';
export const NIKE_ORIGIN = 'https://www.nike.sk';
export const NIKE_HOME = NIKE_ORIGIN + '/';
const KEEP = new Set(['Zápas', '1. polčas', '1.set', 'Stávka bez remízy', 'Počet gólov dom.', 'Počet gólov hos.', 'Počet gólov v zápase', 'Počet gólov 1.polčas',
  'Handicap', 'Obaja dajú gól', 'Víťaz zápasu', 'Víťaz zápasu do rozhodnutia', 'Počet gólov do rozhodnutia', 'Počet setov', 'Handicap sety', 'Počet bodov']);
const pick = (o, keys) => { const r = {}; for (const k of keys) if (o && o[k] !== undefined) r[k] = o[k]; return r; };

// Orezanie odpovede na to, čo server porovnáva (zhodné s inject.js; server oreže ešte raz).
export function trimNike(d) {
  if (!d || !Array.isArray(d.markets)) return d;
  const keep = new Set(d.markets.filter(m => KEEP.has((m.name || '').trim())).map(m => String(m.marketId)));
  return {hasMoreBets: d.hasMoreBets, maxBoxOrder: d.maxBoxOrder,
    sportEvents: (d.sportEvents || []).map(e => pick(e, ['sportEventId', 'participants', 'expiration', 'isLive', 'sportId', 'tournamentName'])),
    markets: d.markets.filter(m => keep.has(String(m.marketId))).map(m => pick(m, ['marketId', 'name'])),
    bets: (d.bets || []).filter(b => keep.has(String(b.marketId))).map(b => pick(b, ['betId', 'marketId', 'sportEventId', 'header', 'selectionGrid']))};
}
export const PAGE_LIMIT = 100;      // archív nike.js:5,471: limit 100 prejde, >~100 = HTTP 400; 100 = polovica strán proti 50
export const MAX_PAGES = 40;        // strop strán jedného reťazca (archív nike.js:472); natívna vetva má 50
export const CATALOGUE_SEC = 600;   // katalóg menu (init-data) sa obnovuje raz za 10 min
export const listPath = (day, menu, order) =>
  `/api-gw/nikeone/v1/boxes/search/portal?date=${day}&limit=${PAGE_LIMIT}&live=false&menu=${menu}&minutes&order=${order}&prematch=true&results=false`;
export const cataloguePath = () => '/api-gw/nikeone/v1/init-data/portal?live=false&prematch=true&results=false';
export const detailPath = id => `/api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId=${encodeURIComponent(id)}`;
// Záložný zoznam menu, keď init-data nepríde (archív nike.js:24-34 – 7 športov + esport hry ako vlastné športy).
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
  if (!/(^|\\.)nike\\.sk$/.test(location.hostname)) return JSON.stringify({s: -2, h: location.hostname});
  const r = await fetch(${JSON.stringify(path)}, {credentials: 'include', signal: AbortSignal.timeout(20000)});
  if (!r.ok) return JSON.stringify({s: r.status});
  const t = await r.text();
  return t.length > 6e6 ? JSON.stringify({s: -3}) : JSON.stringify({s: 200, t});
} catch (e) { return JSON.stringify({s: 0, e: String(e && e.name || e).slice(0, 40)}); } })()`;

export class NikeCollector {
  // Čo sa líši medzi stávkovkami (fortuna.mjs tieto časti prepisuje):
  get site() { return 'nike'; }
  get label() { return 'Niké'; }
  get origin() { return NIKE_ORIGIN; }
  expr(path) { return fetchExpression(path); }
  full(path) { return NIKE_ORIGIN + path; }
  trim(path, data) { return trimNike(data); }
  detailPath(id) { return detailPath(id); }
  body(path) { return null; }            // telo požiadavky v odoslanom zázname (DOXXbet: POST)
  get maxRps() { return 10; }
  get minCap() { return 1; }
  get hotSec() { return 6; }
  get nearSec() { return 20; }
  goal(i) { return i < 60 ? this.nearSec : 60; }      // cieľový interval detailu podľa poradia v zozname hľadaných (server radí od najbližších k surebetu)
  get batch() { return 60; }                          // najviac detailov za jedno kolo
  opts(c) { return {rps: c.nike_rps, roundSec: c.nike_round_sec, hours: c.nike_hours}; }
  // d: {evalAsync(expr) -> text, upload(item), now() s, sleep(ms), plan() -> odpoveď /api/ingest-wanted, say(...), cfg, load(), save(obj)}
  constructor(d) {
    this.d = d;
    const c = this.opts(d.cfg || {});
    this.rpsMax = Math.min(this.maxRps, Math.max(0.2, Number(c.rps) || Math.min(5, this.maxRps)));
    this.roundSec = Math.max(5, Number(c.roundSec) || 10);
    this.hours = Math.min(168, Math.max(6, Number(c.hours) || 32));
    const st = (d.load && d.load()) || {};
    this.cap = Math.min(this.rpsMax, Math.max(this.minCap, Number(st.cap) || this.rpsMax));
    this.blockedUntil = Number(st.blockedUntil) || 0;
    this.last = 0; this.seq = Promise.resolve();      // rad tempa (nie `chain` – to je metóda reťazca zoznamu)
    this.lastDetail = new Map(); this.attempt = new Map(); this.pending = new Map(); this.listAt = 0;
    this.menus = this.fallbackMenus; this.menuAt = 0; this.menuCursor = 0;      // katalóg menu a jeho rotácia
    this.stat = {ok: 0, fail: 0, timeout: 0, lastOk: 0, lastFail: 0, lastStatus: 0, rounds: 0, roundAt: 0, roundEnd: 0, born: d.now(), err: '',
      lists: 0, details: 0, events: 0, ends: {}, cut: 0};
    this.wrongHost = 0;
  }
  get fallbackMenus() {       // záložný zoznam menu: `nike_menus` z config.json, inak archívny zoznam
    const m = this.d.cfg && this.d.cfg.nike_menus;
    return Array.isArray(m) && m.length ? m.map(s => encodeURIComponent(String(s))) : MENUS;
  }
  get rate() { return Math.min(this.cap, this.rpsMax); }
  get K() { return Math.max(1, Math.min(10, Math.ceil(this.rate))); }
  blocked() { return this.d.now() < this.blockedUntil || siteOff(this.d, this.site); }
  get collectAll() { return !!(this.d.cfg && this.d.cfg.collect_all === true); }      // collect_all: posielať surové odpovede
  pace() {       // začiatky požiadaviek po rade, najviac `rate` za sekundu (aj pri súbežných)
    return (this.seq = this.seq.then(async () => {
      const w = 1.1 / this.rate - (this.d.now() - this.last);
      if (w > 0) await this.d.sleep(w * 1000);
      this.last = this.d.now();
    }));
  }
  async get(path, note) {
    if (this.blocked()) return null;
    await this.pace();
    if (this.blocked()) return null;
    let r;
    try { r = JSON.parse(await this.d.evalAsync(this.expr(path))); }
    catch (e) { this.stat.timeout++; this.stat.lastFail = this.d.now(); this.stat.lastStatus = -1; this.pageFail = (this.pageFail || 0) + 1; return null; }
    this.stat.lastStatus = r.s;
    if (r.s === -2) { this.wrongHost++; return null; }                  // karta nie je na stránke stávkovky -> hlavná slučka ju otvorí znova
    if (r.s === 401 || r.s === 403 || r.s === 407 || r.s === 429) {     // blokácia / limit / prihlásenie: 30 min nič, potom pomalšie
      const now = this.d.now();
      // Súbežné odpovede jednej vlny: prvý signál už blokuje a znížil strop – ďalšie nič nemenia
      // (bez toho každá odpoveď znížila strop znova a posunula pauzu). Nový signál po vypršaní platí.
      if (now < this.blockedUntil) return null;
      this.blockedUntil = now + 30 * 60;
      this.cap = Math.max(this.minCap, this.rate * 0.75);
      this.d.save && this.d.save({cap: this.cap, blockedUntil: this.blockedUntil});
      await this.d.upload({url: this.origin + '/__surebet_blocked', body: null, data: {status: r.s, until: this.blockedUntil * 1000}});
      this.d.say && this.d.say(this.label + ': HTTP ' + r.s + ' – zber 30 min stojí, potom tempo ' + this.cap.toFixed(1) + '/s');
      return null;
    }
    if (r.s !== 200) { this.stat.fail++; this.stat.lastFail = this.d.now(); if (r.s === 0) this.pageFail = (this.pageFail || 0) + 1; return null; }
    let data;
    try { data = JSON.parse(r.t); }
    catch (_) { this.stat.fail++; if (looksHtml(r.t)) await reportChallenge(this.d, this.origin); return null; }
    this.stat.ok++; this.stat.lastOk = this.d.now(); this.pageFail = 0;
    const out = this.collectAll ? data : this.trim(path, data);
    // `note(out)` = diagnostické značky pre bránu (pass/strana/počet reťazcov/koniec); do požiadavky nejdú
    await this.d.upload({url: this.full(path) + (note ? note(out) : ''), body: this.body(path), data: out, captured_at: this.d.now()});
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
    this.menuAt = n;
    const found = menuSlugs(await this.get(cataloguePath()));
    if (found.length) this.menus = found;                    // chyba/starší katalóg: ostáva posledný známy
    return this.menus;
  }
  // Dôvod konca reťazca: 'done' = hasMoreBets=false, 'no-cursor', 'repeat' = server vrátil ten istý kurzor, 'cap'.
  step(d, order, page) {
    if (!d || typeof d !== 'object' || d.hasMoreBets !== true) return 'done';
    const next = d.maxBoxOrder;
    if (next === undefined || next === null || String(next) === '') return 'no-cursor';
    if (String(next) === order) return 'repeat';
    return page + 1 >= MAX_PAGES ? 'cap' : 'more';
  }
  // Reťazec = jedna dvojica deň × menu; strany idú po rade. Každá strana nesie `pass`, `pass_started_at`
  // (začiatok prechodu v jednotkách captured_at), `page` a `chains` (koľko reťazcov prechod má), posledná
  // aj `end` – bez `end` je reťazec nedokončený a brána z neho nemaže.
  async chain(day, menu, pass, started, total) {
    let order = '', events = 0;
    for (let page = 0; page < MAX_PAGES; page++) {
      let end = 'more';
      const d = await this.get(listPath(day, menu, order), out => {
        end = this.step(out, order, page);
        return `&pass=${pass}&pass_started_at=${started}&page=${page}&chains=${total}` + (end === 'more' ? '' : '&end=' + end);
      });
      if (!d) { this.stat.cut++; return events; }
      this.stat.lists++;
      events += Array.isArray(d.sportEvents) ? d.sportEvents.length : 0;
      if (end !== 'more') { this.stat.ends[end] = (this.stat.ends[end] || 0) + 1; return events; }
      order = String(d.maxBoxOrder);
    }
  }
  // Menu sa otáčajú v oknách (`rate` menu za kolo), aby katalóg nerástol do dĺžky kola: reťazce súbežne,
  // strany v reťazci po rade. Ceny nevisia na zozname – tie obnovuje plán detailov, takže pomalší prechod
  // katalógom oneskorí len objavenie nových zápasov.
  async lists() {
    const menus = await this.catalogue();
    const window = [];
    const take = Math.min(menus.length, Math.max(1, Math.ceil(this.rate)));
    for (let i = 0; i < take; i++) window.push(menus[(this.menuCursor + i) % menus.length]);
    this.menuCursor = (this.menuCursor + take) % menus.length;
    const chains = [];
    for (const day of days(this.d.now() * 1000, this.hours)) for (const menu of window) chains.push([day, menu]);
    const pass = String(Math.round(this.d.now() * 1000)), started = this.d.now();   // začiatok prechodu (s, ako captured_at)
    let events = 0;
    await this.pool(chains, async ([day, menu]) => { events += await this.chain(day, menu, pass, started, chains.length); }, this.K);
    this.stat.events = events;
  }
  due(id, sec) {
    const n = this.d.now();
    return !this.pending.has(id) && n - (this.lastDetail.get(id) || 0) >= sec && n - (this.attempt.get(id) || 0) >= 5;
  }
  detail(id) {
    id = String(id);
    if (this.pending.has(id)) return this.pending.get(id);
    this.attempt.set(id, this.d.now());
    const task = this.get(this.detailPath(id)).then(data => { if (data) { this.lastDetail.set(id, this.d.now()); this.stat.details++; } return data; })
      .finally(() => this.pending.delete(id));
    this.pending.set(id, task);
    return task;
  }
  wanted() { const w = (this.d.plan() || {}).wanted; return Array.isArray(w && w[this.site]) ? [...new Set(w[this.site].map(String))] : []; }
  hot() { const p = this.d.plan() || {}; const fresh = Number.isFinite(p.at) && this.d.now() - p.at < 60; const h = p.hot; return fresh && Array.isArray(h && h[this.site]) ? [...new Set(h[this.site].map(String))] : []; }
  async details() {      // prvých 60 hľadaných každých 20 s, ostatné po 60 s; najdlhšie neobnovené (voči cieľu) prvé, najviac 60 za kolo
    const n = this.d.now(), goal = i => this.goal(i);
    const todo = this.wanted().map((id, i) => [id, n - (this.lastDetail.get(id) || 0), i]).filter(([id, , i]) => this.due(id, goal(i)))
      .sort((a, b) => b[1] / goal(b[2]) - a[1] / goal(a[2]) || a[2] - b[2]).slice(0, this.batch);
    await this.pool(todo, ([id, , i]) => { if (this.due(id, goal(i))) return this.detail(id); }, this.K);
  }
  async hotOnce() {      // zápasy blízko surebetu: detail každých 6 s
    const todo = this.hot().filter(id => this.due(id, this.hotSec));
    await this.pool(todo, id => { if (this.due(id, this.hotSec)) return this.detail(id); }, Math.min(3, this.K));
  }
  async round() {
    this.stat.roundAt = this.d.now();
    const lists = this.d.now() - this.listAt >= this.roundSec - 0.5;
    if (lists) this.listAt = this.d.now();
    // Pomalá strana katalógu nemá zdržať detail; obe vetvy používajú to isté tempo.
    const results = await Promise.allSettled([lists ? this.lists() : null, this.details()]);
    const failed = results.find(r => r.status === 'rejected');
    if (failed) this.stat.err = String(failed.reason?.message || failed.reason).slice(0, 80);
    this.stat.roundEnd = this.d.now(); this.stat.rounds++;
    for (const m of [this.lastDetail, this.attempt]) while (m.size > 5000) m.delete(m.keys().next().value);
  }
  state() {       // rovnaký tvar ako hlásenie karty rozšírenia -> panel ukáže stav bez zmeny servera
    const n = this.d.now(), ago = t => t ? Math.round(n - t) : -1, s = this.stat;
    return {site: this.site, tab: 'automat', born: ago(s.born), collect: true, rps: +this.rate.toFixed(2), hidden: false, leader: true, lock_other_age: -1,
      blocked_for: this.blocked() ? Math.max(0, Math.round(this.blockedUntil - n)) : 0, wanted: this.wanted().length, hot: this.hot().length, hybrid: false, fill: 0,
      rounds: s.rounds, round_start: ago(s.roundAt), round_end: ago(s.roundEnd), running: s.roundAt > s.roundEnd, ok: s.ok, fail: s.fail, timeout: s.timeout,
      last_ok: ago(s.lastOk), last_fail: ago(s.lastFail), last_status: s.lastStatus, tick: 0, err: s.err || ''};
  }
  // Hlavná slučka; skončí, keď `stopped()` alebo keď stránka prestane odpovedať (volajúci kartu otvorí znova).
  async run(stopped) {
    let stateAt = 0, hotBusy = false;
    for (;;) {
      if (stopped()) return 'stopped';
      if (this.wrongHost >= 3 || (this.pageFail || 0) >= 8) return 'page';
      const n = this.d.now();
      if (n - stateAt >= 20) { stateAt = n; try { await this.d.upload({url: this.origin + '/__surebet_state', body: null, data: this.state()}); } catch (_) {} }
      if (!this.blocked()) {
        if (!hotBusy) { hotBusy = true; this.hotOnce().catch(() => {}).finally(() => { hotBusy = false; }); }
        await this.round();
      }
      await this.d.sleep(1000);
    }
  }
}
