// Samostatný zberač Niké (prematch) – rovnaké verejné dáta a rovnaký tvar odosielania ako rozšírenie (extension/inject.js),
// len ho neriadi stránka, ale tento program: každú požiadavku vykoná OTVORENÁ STRÁNKA nike.sk (fetch v jej kontexte),
// takže časovače nebrzdí uspatá karta a beží to aj bez rozšírenia (napr. na počítači, ktorý ide 24/7).
// Katalóg menu si zberač objaví z init-data/portal (ten istý verejný endpoint, ktorý si načítava web); bez neho platí
// záložný zoznam MENUS / `nike_menus` z config.json. Menu sa otáčajú v oknách, aby katalóg nenaťahoval kolo.
// Zásady: len čítanie ponuky, žiadne prihlásenie. Odmietnutie preberá trvalý zákaz brány.
// Bez siete a bez Chrome sa dá testovať (všetko okolie prichádza cez `d`).
import {siteOff, looksHtml} from './plan.mjs';
import {AdaptiveRate, restrictedStatus, retryAfter, statusOf} from './adaptive-rate.mjs';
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
  if (r.headers.get('cf-mitigated') === 'challenge') return JSON.stringify({s: 'challenge', retry: r.headers.get('Retry-After')});
  if (!r.ok) return JSON.stringify({s: r.status, retry: r.headers.get('Retry-After')});
  const t = await r.text();
  return t.length > 6e6 ? JSON.stringify({s: -3}) : JSON.stringify({s: 200, t});
} catch (e) { return JSON.stringify({s: 0, e: String(e && e.name || e).slice(0, 40)}); } })()`;

// Plánovanie (zhodné s `cdp_source.py`): kurz platí `PRE_MAX_AGE` od capture, preto sa detail žiada,
// keď je cena v polovici platnosti (`REFRESH_SEC` = target z plánu brány). Prvý detail má zaručený
// podiel dávky a objavovanie strop strán na kolo, aby nové zápasy a dlhé reťazce nevytlačili obnovu cien.
export const PRE_MAX_AGE = 120;        // zhodné s mapping.PRE_MAX_AGE (platnosť kurzu po capture)
const REFRESH_SEC = PRE_MAX_AGE / 2;   // polovica platnosti = čas ďalšieho detailu
const RETRY_SEC = 5;                   // neúspešný pokus sa neopakuje skôr
const FIRST_SHARE = 1 / 3;             // prvý detail: najviac tretina dávky na kolo
const EXPIRY_SEC = 2;                  // zápas, ktorý začne skôr, kurz nestihne byť použiteľný
const DISCOVERY_SHARE = 1 / 3;         // objavovanie: najviac tretina tempa na kolo
const PRIORITY_SHARE = 5;             // každá piata požiadavka pre pozadie, ďalšia pre neznáme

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
  get maxRps() { return 10; }            // technický strop transportu (nie povolenie!); povolenie = `${site}_hard_max_rps`
  get minCap() { return 1; }
  get rateKey() { return this.site; }
  get hotSec() { return 6; }
  get batch() { return 60; }                          // najviac detailov za jedno kolo
  opts(c) { return {rps: c.nike_rps, roundSec: c.nike_round_sec, hours: c.nike_hours, tech: c.nike_technical_max_rps}; }
  // d: {evalAsync(expr) -> text, upload(item), now() s, sleep(ms), plan() -> odpoveď /api/ingest-wanted, say(...), cfg, load(), save(obj)}
  constructor(d) {
    this.d = d;
    const c = this.opts(d.cfg || {});
    const cfgnum = (v, fallback) => v === null || v === undefined || !Number.isFinite(Number(v)) ? fallback : Number(v);
    // `nike_rps` = schválený rozpočet a zároveň strop, kým operátor nenastaví `nike_hard_max_rps`; platí
    // presne (0 znamená nula požiadaviek, žiadne tiché minimum). `nike_technical_max_rps` = len technický
    // strop transportu – povolenie z neho nikdy nevzniká a rast tempa riadi výlučne povolený strop.
    // Dediči (Fortuna/DOXX) si nechávajú pôvodné čítanie svojho tempa – kľúč sa líši podľa stávkovky.
    const legacy = this.site === 'nike' ? cfgnum(c.rps, 1) : Math.min(this.maxRps, Math.max(0.2, Number(c.rps) || 1));
    const technical = Math.min(this.maxRps, Math.max(0, cfgnum(c.tech, this.maxRps)));
    this.adaptive = new AdaptiveRate(d, this.rateKey, legacy, 1.1, technical, false, this.minCap);
    this.roundSec = Math.max(5, Number(c.roundSec) || 10);
    this.hours = Math.min(168, Math.max(6, Number(c.hours) || 32));
    const st = (d.load && d.load()) || {};
    this.blockedUntil = Number(st.blockedUntil) || 0;
    this.lastDetail = new Map(); this.attempt = new Map(); this.pending = new Map(); this.listAt = 0;
    this.menus = this.fallbackMenus; this.menuAt = 0; this.menuCursor = 0;      // katalóg menu a jeho rotácia
    this.stat = {ok: 0, fail: 0, timeout: 0, lastOk: 0, lastFail: 0, lastStatus: 0, rounds: 0, roundAt: 0, roundEnd: 0, born: d.now(), err: '',
      lists: 0, details: 0, events: 0, ends: {}, cut: 0};
    this.lanes = {fair: 0, first: 0, useful: 0};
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
  blocked() { return this.adaptive.paused() || this.d.now() < this.blockedUntil || siteOff(this.d, this.site); }
  get collectAll() { return !!(this.d.cfg && this.d.cfg.collect_all === true); }      // collect_all: posielať surové odpovede
  isRefresh(path) { return path.includes('/extended/'); }
  validResponse(path, data) {
    if (path.includes('/init-data/')) return Array.isArray(data?.menu?.items);
    // Stránka zoznamu: brána zo zoznamu číta len sportEvents/bets, preto čiastočná odpoveď bez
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
  async get(path, note, stillEligible) {
    if (!await this.adaptive.pace(() => this.blocked()) || this.blocked() || (stillEligible && !stillEligible())) return null;
    const startedAt = this.d.now(), kind = this.isRefresh(path) ? 'refresh' : 'discovery';
    const observe = (outcome, retry = 0) => this.adaptive.observe(startedAt, outcome, kind, outcome === 'ok' && (this.pressure?.() ?? false), retry);
    let r;
    try { r = JSON.parse(await this.d.evalAsync(this.expr(path))); }
    catch (e) { if (e?.code !== 'CDP_NOT_SENT') observe('transient'); this.stat.timeout++; this.stat.lastFail = this.d.now(); this.stat.lastStatus = -1; this.pageFail = (this.pageFail || 0) + 1; return null; }
    this.stat.lastStatus = r.s;
    if (r.s === -2) { this.wrongHost++; return null; }
    const retry = retryAfter(r.retry, this.d.now());
    if (restrictedStatus(r.s)) { await this.restrict(startedAt, kind, r.s, retry); return null; }
    if (r.s !== 200) { observe(statusOf(r.s), retry); this.stat.fail++; this.stat.lastFail = this.d.now(); if (r.s === 0) this.pageFail = (this.pageFail || 0) + 1; return null; }
    let data;
    try { data = JSON.parse(r.t); }
    catch (_) {
      if (looksHtml(r.t)) await this.restrict(startedAt, kind, 'challenge', 0);
      else observe('invalid');
      this.stat.fail++; return null;
    }
    if (this.blocked()) return null;       // ďalšia rozbehnutá odpoveď nesmie po zákaze nahrať dáta
    if (!this.validResponse(path, data)) { observe('invalid'); this.stat.fail++; return null; }
    observe('ok');
    const capturedAt = this.d.now();
    this.stat.ok++; this.stat.lastOk = this.d.now(); this.pageFail = 0;
    const out = this.collectAll ? data : this.trim(path, data);
    // `note(out)` = diagnostické značky pre bránu (pass/strana/počet reťazcov/koniec); do požiadavky nejdú
    await this.d.upload({url: this.full(path) + (note ? note(out) : ''), body: this.body(path), data: out, captured_at: capturedAt});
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
    const window = [], take = Math.min(menus.length, Math.max(1, Math.ceil(this.paceRate())));
    for (let i = 0; i < take; i++) window.push(menus[(this.menuCursor + i) % menus.length]);
    this.menuCursor = (this.menuCursor + take) % menus.length;
    const chains = [];
    for (const day of days(this.d.now() * 1000, this.hours)) for (const menu of window) chains.push({day, menu, order: '', page: 0, seen: new Set()});
    return {id: String(Math.round(this.d.now() * 1000)), started: this.d.now(), total: chains.length, chains, cursor: 0, pages: 0};
  }
  async page(chain, pass) {
    let end = 'more';
    const d = await this.get(listPath(chain.day, chain.menu, chain.order), out => {
      end = this.step(out, chain);
      return `&pass=${pass.id}&pass_started_at=${pass.started}&page=${chain.page}&chains=${pass.total}` + (end === 'more' ? '' : '&end=' + end);
    });
    if (!d) { this.stat.cut++; return 'cut'; }        // chyba/blok: reťazec bez `end`, brána z prechodu nemaže
    this.stat.lists++;
    pass.pages++;
    this.stat.events += Array.isArray(d.sportEvents) ? d.sportEvents.length : 0;
    if (end !== 'more') { this.stat.ends[end] = (this.stat.ends[end] || 0) + 1; return end; }
    chain.seen.add(Number(d.maxBoxOrder));
    chain.order = String(d.maxBoxOrder);
    chain.page++;
    return 'more';
  }
  // Menu sa otáčajú v oknách (`ceil(rate)` menu na prechod), aby katalóg nerástol do dĺžky kola; prechod
  // sa zastropuje počtom strán na kolo a pokračuje v ďalšom kole. Ceny nevisia na zozname – tie obnovuje
  // plán detailov, takže pomalší prechod katalógom oneskorí len objavenie nových zápasov.
  async lists() {
    let budget = this.discoveryBudget();
    if (!this.pass) {
      const menus = await this.catalogue();
      if (!menus.length) return;
      this.pass = this.newPass(menus);
      this.stat.events = 0;
    }
    const pass = this.pass;
    while (budget-- > 0 && pass.cursor < pass.chains.length && !this.blocked()) {
      if (await this.page(pass.chains[pass.cursor], pass) !== 'more') pass.cursor++;
    }
    if (pass.cursor >= pass.chains.length) this.pass = null;     // prechod dokončený (aj s prerušenými reťazcami)
  }
  due(id, sec, n = this.d.now()) {
    return !this.pending.has(id) && n - (this.lastDetail.get(id) || 0) >= sec && n - (this.attempt.get(id) || 0) >= RETRY_SEC;
  }
  detail(id, stillEligible) {
    id = String(id);
    if (this.pending.has(id)) return this.pending.get(id);
    if (!stillEligible) this.attempt.set(id, this.d.now());
    const task = this.get(this.detailPath(id), undefined, stillEligible && (() => {
      if (!stillEligible()) return false;
      this.attempt.set(id, this.d.now());
      return true;
    }))
      .then(data => { if (data) { this.lastDetail.set(id, this.d.now()); this.stat.details++; } return data; })
      .finally(() => this.pending.delete(id));
    this.pending.set(id, task);
    return task;
  }
  wanted() { const w = (this.d.plan() || {}).wanted; return Array.isArray(w && w[this.site]) ? [...new Set(w[this.site].map(String))] : []; }
  hot() { const p = this.d.plan() || {}; const fresh = Number.isFinite(p.at) && this.d.now() - p.at < 60; const h = p.hot; return fresh && Array.isArray(h && h[this.site]) ? [...new Set(h[this.site].map(String))] : []; }
  // Riadky plánu detailov: brána posiela `detail[site]` = [id, target, prior, start], kde `target` je
  // čas ďalšieho detailu (vek ceny) a `prior` = ceny už sú. Starší plán nesie len `wanted`.
  rows() {
    const p = this.d.plan() || {}, frag = p.detail && p.detail[this.site];
    if (Array.isArray(frag)) {
      if (this.site === 'nike' && this.priorityRows?.plan === frag) return this.priorityRows.rows;
      const out = [];
      for (const r of frag) {
        if (!Array.isArray(r) || r.length < 3 || r[0] === null || r[0] === undefined) continue;
        const target = Number(r[1]);
        if (!Number.isFinite(target)) continue;
        out.push({id: String(r[0]), target, prior: r[2] === 1 || r[2] === true,
          start: r[3] === null || r[3] === undefined || !Number.isFinite(Number(r[3])) ? null : Number(r[3])});
        if (this.site === 'nike' && r.length >= 6) {
          out[out.length - 1].keys = Number.isFinite(r[4]) ? r[4] : null;
          out[out.length - 1].capture = Number.isFinite(r[5]) ? r[5] : 0;
        }
      }
      if (out[0]?.capture !== undefined) this.priorityRows = {plan: frag, rows: out};
      return out;
    }
    return this.wanted().map(id => ({id, prior: this.lastDetail.has(id), start: null,
      target: (this.lastDetail.get(id) || 0) + REFRESH_SEC}));
  }
  eligible(row, now) { return row.start === null || row.start - now > EXPIRY_SEC; }
  firstReserve() { return this.batch > 1 ? Math.max(1, Math.min(this.batch - 1, Math.floor(this.batch * FIRST_SHARE))) : 0; }
  nextPriority(rows, now, tried) {
    let first, fair, useful, score = 0;
    const age = r => Math.max(r.capture, this.attempt.get(r.id) || 0);
    const earlier = (a, b) => (a.start ?? Infinity) < (b.start ?? Infinity)
      || (a.start === b.start && a.id < b.id);
    const older = (a, b) => !b || age(a) < age(b) || (age(a) === age(b) && earlier(a, b));
    for (const r of rows) {
      if (tried?.has(r.id) || !this.eligible(r, now) || !this.due(r.id, REFRESH_SEC, now)) continue;
      if (now - age(r) >= PRE_MAX_AGE) {
        if (r.keys === null) {
          if (older(r, first)) first = r;
        } else if (older(r, fair)) fair = r;
      }
      if (!(r.keys > 0)) continue;
      const horizon = (r.start ?? Infinity) - now;
      const gain = r.keys * (horizon <= 3600 ? 6 : horizon <= 21600 ? 3 : 1);
      if (gain > score || (gain === score && older(r, useful))) {
        useful = r; score = gain;
      }
    }
    const turn = this.turn % PRIORITY_SHARE;
    if (turn === 0 && fair) return [fair, 'fair'];
    if (turn === 1 && first) return [first, 'first'];
    return useful ? [useful, 'useful'] : first ? [first, 'first'] : fair ? [fair, 'fair'] : null;
  }
  async priorityDetails(rows) {
    // Tempo riadi get(); ďalší zápas vždy vyberáme z aktuálneho plánu, nie z minútovej fronty.
    const tried = new Set();
    for (let i = 0; i < this.batch && !this.blocked(); i++) {
      const choice = this.nextPriority(rows, this.d.now(), tried);
      if (!choice) break;
      const [row, lane] = choice;
      tried.add(row.id);
      await this.detail(row.id, () => {
        const latest = this.rows(), current = latest === rows ? row : latest.find(r => r.id === row.id);
        if (!current || !this.eligible(current, this.d.now())) return false;
        this.turn++;
        this.lanes[lane]++;
        return true;
      }).catch(() => {});
      rows = this.rows();
    }
  }
  // Obnova cien a prvý detail. Priority: ceny po svojom targete (najstaršie prvé), prvý detail má
  // zaručený podiel dávky a medzi sebou sa strieda (najdlhšie neattemptovaný prvý), takže nové zápasy
  // nevytlačia obnovu už ponúkaných cien. Zápas, ktorý začne skôr než detail stihne prísť, sa preskočí.
  async details() {
    const rows = this.rows();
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
        if (picked.has(r.id) || !this.due(r.id, REFRESH_SEC)) continue;
        picked.add(r.id); todo.push(r); n++;
      }
    };
    const reserve = this.firstReserve();
    fill(due, this.batch - reserve, this.batch);    // ceny po targete: zvyšok dávky (rezerva pre prvé detaily)
    fill(first, this.batch, reserve);               // prvý detail: zaručený, ale konečný podiel
    fill(due, this.batch, this.batch);              // rezerva sa vráti obnove, keď nové zápasy nie sú
    fill(first, this.batch, this.batch);            // a naopak voľné miesto patrí novým zápasom
    await this.pool(todo, r => { if (this.due(r.id, REFRESH_SEC)) return this.detail(r.id); }, this.K);
  }
  async hotOnce() {      // zápasy blízko surebetu: detail každých 6 s (štartujúci sa už neobnovuje)
    const now = this.d.now(), starts = new Map(this.rows().map(r => [r.id, r.start]));
    const todo = this.hot().filter(id => this.eligible({start: starts.get(id) ?? null}, now) && this.due(id, this.hotSec));
    await this.pool(todo, id => { if (this.due(id, this.hotSec)) return this.detail(id); }, Math.min(3, this.K));
  }
  // Adaptívne tempo: `pressure` = ceny práve chýbajú/vypršali, takže tempo je pod potrebou;
  // `workload` = obmedzené čísla pre telemetriu (žiadne zoznamy – ide do stavu každých 20 s).
  pressure() {
    const p = this.d.plan() || {}, n = p.overdue && p.overdue[this.site];
    if (Number.isFinite(p.refresh_due?.[this.site])) return p.refresh_due[this.site] > 0;
    if (Number.isFinite(n)) return n > 0;
    return this.wanted().length > 0;      // starý plán: `wanted` = chýbajúci alebo vypršaný detail
  }
  workload() {
    const now = this.d.now(), rows = this.rows();
    let pending = 0, due = 0, overdue = 0;
    for (const r of rows) {
      if (!this.eligible(r, now)) continue;
      if (!r.prior) { pending++; continue; }
      if (r.target <= now) due++;
      if (r.target + REFRESH_SEC <= now) overdue++;     // target = posledné potvrdenie + REFRESH_SEC
    }
    const pass = this.pass, p = this.d.plan() || {};
    const summary = {plan_rows: rows.length, pending, due, overdue, hot: this.hot().length, batch: this.batch,
      first_reserve: this.firstReserve(), discovering: pass ? 1 : 0, pages: pass ? pass.pages : 0,
      chains: pass ? pass.total : 0, budget: this.discoveryBudget(),
      plan_age: Number.isFinite(p.at) ? Math.round(now - p.at) : -1};
    if (rows[0]?.capture !== undefined) Object.assign(summary, {
      useful_due: p.refresh_due?.[this.site] ?? 0, fair_attempts: this.lanes.fair,
      first_attempts: this.lanes.first, useful_attempts: this.lanes.useful,
      list_ok: this.stat.lists, detail_ok: this.stat.details,
    });
    return summary;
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
      adaptive_rate: this.adaptive.snapshot(this.workload?.() ?? null),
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
