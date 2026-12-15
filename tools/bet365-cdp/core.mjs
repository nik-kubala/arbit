// Logika samostatného Bet365 automatu (bez siete a bez Chrome – dá sa testovať samostatne).
// Zásady ako pri rozšírení: len čítanie otvorenej stránky, žiadne kliknutie na kurz/tiket/účet, pri blokácii
// alebo výzve na overenie okamžitý STOP, adresy sa skladajú iba z čísel z plánu servera.
const HOSTS = ['www.365365104.com', '365365104.com', 'www.bet365.com', 'bet365.com'];
// Server: SUREBET_BET365_ORIGIN=https://www.bet365.com, aby karty automatu spadali pod Zap rozšírenie (allowedPage).
export function bet365Origin(v) {
  if (!v) return 'https://www.365365104.com/#';
  const u = new URL(v);
  if (u.protocol !== 'https:' || !HOSTS.includes(u.hostname) || u.pathname !== '/' || u.search || u.hash)
    throw new Error('SUREBET_BET365_ORIGIN musí byť https://<' + HOSTS.join('|') + '>');
  return u.origin + '/#';
}
const ORIGIN = bet365Origin(process.env.SUREBET_BET365_ORIGIN);
const digits = v => typeof v === 'string' && /^\d{1,12}$/.test(v);

export const freshPlan = (p, now) => p?.bet365?.enabled === true && p.bet365.version === 2 && Number.isFinite(p.at)
  && p.at > 0 && now - p.at <= 60 && p.at <= now + 2;
export const safeTarget = t => !!t && digits(t.event_id) && Number.isFinite(t.start) && Array.isArray(t.markets)
  && t.markets.every(k => typeof k === 'string');
export const listOk = id => typeof id === 'string' && /^[JETHV]\d{1,12}$/.test(id);

export function detailRoute(t, phase) {
  if (t.sport === 'tennis' && digits(t.comp)) return ORIGIN + '/AC/B13/C' + t.comp + '/D8/E' + t.event_id + '/F8/I0/';
  if (t.sport === 'volleyball' && digits(t.comp)) return ORIGIN + '/AC/B91/C' + t.comp + '/D19/E' + t.event_id + '/F19/';
  return ORIGIN + '/AC/B1/C1/D8/E' + t.event_id + '/F3/I' + (phase === 'asian' ? '3' : '1') + '/';
}
// Ten istý zoznam pre iný trh = iný kód G v adrese (naživo 11. 11. 2026): jedna stránka dá celý trh pre všetky jej zápasy.
export const LIST_G = {h2h: '40', totals: '981', btts: '10150', dc: '10114'};
const G_MARKET = Object.fromEntries(Object.entries(LIST_G).map(([k, v]) => [v, k]));
export const LIST_MARKETS = Object.keys(LIST_G);
export function listRoute(id, period, market = 'h2h') {
  const g = LIST_G[market] || '40';
  if (id[0] === 'T') return ORIGIN + '/AC/B13/C1/D1002/E' + id.slice(1) + '/F1/G83/';
  if (id[0] === 'E') return ORIGIN + '/AC/B1/C1/D1002/E' + id.slice(1) + '/G' + g + '/';
  return ORIGIN + '/AC/B1/C1/D1002/G' + g + '/J' + id.slice(1) + '/Q1/F^' + period + '/';
}
const LINES_RE = /^\/AC\/B(17|91)\/C(\d{1,12})\/D48\/E(\d{1,9})\/F(\d{1,4})\/(?:N\d{1,3}\/)?$/;
export function listKey(url, wantMarket) {
  let u, h;
  try { u = new URL(url); h = decodeURIComponent(u.hash.slice(1)); } catch (_) { return null; }
  if (u.protocol !== 'https:' || !HOSTS.includes(u.hostname)) return null;
  let m = /^\/AC\/B1\/C1\/D1002\/G(\d{1,6})\/J(\d{1,4})\/(?:I\d{1,3}\/)?Q1\/F\^(\d{1,5})\/$/.exec(h);
  if (m) return G_MARKET[m[1]] ? (wantMarket ? G_MARKET[m[1]] : 'J' + m[2]) : null;
  m = /^\/AC\/B13\/C1\/D1002\/E(\d{1,12})\/F1\/G83\/$/.exec(h);
  if (m) return wantMarket ? 'h2h' : 'T' + m[1];
  m = LINES_RE.exec(h);       // hokej / volejbal: stránka súťaže (víťaz, pri hokeji aj góly); hokej „3 možnosti“ = riadny čas
  if (m) return wantMarket ? (m[1] === '17' && m[3] === '170008' && m[4] === '20' ? 'regtime' : 'h2h') : (m[1] === '17' ? 'H' : 'V') + m[2];
  m = /^\/AC\/B1\/C1\/D1002\/E(\d{1,12})\/G(\d{1,6})\/$/.exec(h);
  return m && G_MARKET[m[2]] ? (wantMarket ? G_MARKET[m[2]] : 'E' + m[1]) : null;
}
export const listMarketOf = url => listKey(url, true);
// Bet365 si za adresu dopĺňa vlastné časti (P…/H…); zakódované ^ berieme ako rovnaké.
export function matchesRoute(actual, expected) {
  let a, e;
  try { a = decodeURIComponent(actual); e = decodeURIComponent(expected); } catch (_) { return false; }
  return a.startsWith(e) && /^(?:[PH]\d+\/)*$/.test(a.slice(e.length));
}

// Výraz, ktorý sa vyhodnotí v stránke: použije TÚ ISTÚ čítačku ako rozšírenie (extension/bet365-dom.js) a v stránke
// po sebe nenechá nič. `prev` nesie časy, odkedy stránka ukazuje rovnakú cenu (len počas jednej návštevy).
export function readExpression(domSrc, o) {
  return `(() => { const module = {exports: {}};
${domSrc}
;const R = module.exports, o = ${JSON.stringify({now: o.now, prev: o.prev || [], clickAsian: !!o.clickAsian, keyAsian: !!o.keyAsian, diag: !!o.diag, heads: !!o.heads, expand: o.expand || [], expandKey: !!o.expandKey, mem: !!o.mem, catalog: o.catalog === true ? 'soccer' : (o.catalog || '')})};
// Stránka ligy má po prepnutí trhu v adrese príponu (…/E<liga>/G981/N0/, naživo 11. 11. 2026) – pre čítačku aj server je to ten istý zoznam.
const prev = new Map(o.prev), href = location.href.replace(/(\\/D1002\\/E\\d{1,12}\\/G\\d{1,6}\\/)N\\d{1,3}\\/$/, '$1'), main = document.querySelector('[role="main"]');
const text = main ? (main.textContent || '') : '', body = document.body ? (document.body.textContent || '') : '';
const out = {href, visible: document.visibilityState !== 'hidden', en: /Full Time Result|Asian Lines|Top Leagues|Both Teams to Score/.test(text), nocontent: /obsah sa nedá zobraziť|content (?:is not|cannot be) (?:available|displayed)/i.test(text)};
// Oklieštený obsah (11. 11. 2026 naživo): stránka je prihlásená a v jazyku účtu (<html lang="sk">), požiadavka o obsah ide správne
// (lid=26), no Bet365 väčšinu času vráti obsah ako neprihlásenému – anglické názvy trhov, bez menších líg (detail „stránka už nie je
// k dispozícii“, odpoveď dĺžky 0) a bez ázijských stávok. foreign = taký obsah vidno; native = futbalová stránka má obsah v jazyku účtu.
// Odhlásené okno (12. 11. 2026 naživo: po novom spustení Chrome po uspaní PC): v hornej lište je tlačidlo „Prihlásiť“ namiesto
// zostatku. Zberač vtedy číta len ponuku pre neprihlásených – hlási to v status.json, prihlásenie robí používateľ.
out.loggedOut = false; { let k = 0; for (const el of document.body && typeof document.body.querySelectorAll === 'function' ? document.body.querySelectorAll('div, button, span, a') : []) { if (++k > 600) break; if (!el.children.length && /^(?:Prihlásiť|Prihlásiť sa|Log In|Login)$/.test((el.textContent || '').trim())) { const b = el.getBoundingClientRect(); if (b.width && b.top >= 0 && b.top < 80) { out.loggedOut = true; break; } } } }
const hl = String((document.documentElement || {}).lang || '').toLowerCase(), enMarks = /Full Time Result|Asian Lines|Both Teams to Score|Double Chance|To Win Match/.test(text);
out.foreign = !!hl && !hl.startsWith('en') && enMarks;
// Plný obsah sa uzná len podľa jasného znaku: názov trhu v jazyku účtu (slovensky „Konečný výsledok“); pri inom jazyku účtu
// futbalová stránka s cenami bez anglických názvov. Stránka bez jasného znaku stav nemení.
out.native = !!hl && !hl.startsWith('en') && !enMarks && /\\/B1\\//.test(href) && !!main && main.querySelectorAll('.rgl-4a5de5, .rgl-f8e95e').length > 2
  && (!hl.startsWith('sk') || /Konečný výsledok|Ázijské stávky|Dvojitá šanca/.test(text));
if (R.listId(href)) {
  const list = R.readList(document, href, o.now, prev), n = list ? list.rows.length : 0;
  out.list = list; out.blocked = !n && R.blockedPage(text || body); out.unavailable = !n && R.unavailablePage(text);
} else {
  const data = R.read(document, href, o.now, prev) || R.readTennis(document, href, o.now, prev);
  out.data = data; out.blocked = !data && R.blockedPage(text || body); out.unavailable = !data && R.unavailablePage(text);
  if (data && o.expand && o.expand.length) {      // zavretý trh (napr. Dvojitá šanca): kliknutie len na NADPIS trhu
    for (const card of document.querySelectorAll('[role="main"] .rrb-48')) {
      const heading = card.querySelector('.rrb-e638');
      // Ako pri alternatívnom AH (11. 11. naživo): kliknutie trh neotvorí, Enter na nadpise (tlačidlo) áno -> nadpis dostane zameranie
      // a Enter pošle automat. Kliknutie myšou ostáva len pre prostredie bez klávesu.
      if (heading && o.expandKey && o.expand.includes((heading.textContent || '').trim()) && !card.querySelector('.rgl-43895c')) { const btn = card.querySelector('[role="button"]') || heading; if (typeof btn.focus === 'function') { btn.focus(); if (document.activeElement === btn) { out.expandFocus = true; break; } } }
      if (heading && o.expand.includes((heading.textContent || '').trim()) && !card.querySelector('.rgl-43895c')) { const b = heading.getBoundingClientRect(); if (b.width && b.top > 0 && b.bottom < innerHeight) out.expandAt = [Math.round(b.left + Math.min(b.width / 2, 60)), Math.round(b.top + b.height / 2)]; }
    }
  }
  if (data && o.clickAsian) {
    // Rozbalenie zavretého trhu „Alternatívny ázijský handicap“: kliknutie len na NADPIS trhu (ako rozšírenie).
    for (const card of document.querySelectorAll('[role="main"] .rrb-48')) {
      const heading = card.querySelector('.rrb-e638');
      if (!heading || !['Alternatívne stávky - Ázijský hendikep', 'Alternative Asian Handicap'].includes((heading.textContent || '').trim())) continue;
      const box = card.querySelector('.pgu-0ab524');
      if ((box && box.style && box.style.height === '0px') || !card.querySelector('.rgl-43895c')) {
        // 11. 11. 2026 (naživo): po kliknutí (skriptom aj myšou) sa dáta načítali, ale trh ostal zavretý; klávesom Enter na nadpise
        // (nadpis je tlačidlo, role=button) sa otvoril hneď. Stránka preto nadpisu len dá zameranie a Enter pošle automat (altFocus).
        const btn = card.querySelector('[role="button"]') || heading;
        if (o.keyAsian && typeof btn.focus === 'function') { btn.focus(); if (document.activeElement === btn) out.altFocus = true; }
        else { heading.click(); out.clicked = true; }
      }
    }
  }
}
if (out.unavailable) out.snip = text.replace(/\s+/g, ' ').slice(0, 200);
if (o.heads && main) { out.heads = [...main.querySelectorAll('.rrb-e638')].slice(0, 30).map(e => (e.textContent || '').trim());
  // počet vykreslených buniek hlavného trhu „Ázijský hendikep“ (záložka je načítaná, aj keď čiara nekončí na .5)
  out.ahCells = 0; for (const c of main.querySelectorAll('.rrb-48')) { const n = ((c.querySelector('.rrb-e638') || {}).textContent || '').trim(); if (n === 'Ázijský hendikep' || n === 'Asian Handicap') out.ahCells += c.querySelectorAll('.rgl-43895c').length; } }
if (o.diag && main) { out.diag = []; for (const el of main.querySelectorAll('*')) { if (el.children.length) continue; const tx = (el.textContent || '').trim(); if (!tx || tx.length > 32) continue; const b = el.getBoundingClientRect(); if (b.top > 330 || b.height === 0) continue; out.diag.push([tx, String(el.className).slice(0, 40), Math.round(b.left), Math.round(b.top)]); if (out.diag.length >= 60) break; } }
// Nezávislý režim (11. 11. 2026): stránka (React) drží pri každom riadku zoznamu údaje zápasu – číslo (FI), mená, začiatok (BC)
// a adresu dát, ku ktorým riadky patria (uzol CL). Čítajú sa len objekty už načítanej stránky: žiadna požiadavka navyše,
// žiadne klikanie. Pri zmene stavby stránky ostane výsledok prázdny (zoznam 1/X/2 sa číta ďalej z textu stránky).
if (o.mem && main) { out.mem = {key: '', rows: []}; try { const seen = new Set(); let fk = '';
  for (const el of main.querySelectorAll('div')) { if (!fk) fk = Object.keys(el).find(k => k.startsWith('__reactFiber$')) || ''; let f = fk && el[fk], st = null;
    for (let i = 0; f && i < 3 && !st; i++, f = f.return) { const p = f.memoizedProps; if (p && p.detailsStem && p.detailsStem.data) st = p.detailsStem; }
    const fi = st && st.data.FI; if (typeof fi !== 'string' || !/^\\d{1,12}$/.test(fi) || seen.has(fi)) continue; seen.add(fi);
    let lg = ''; for (let a = st.parent, j = 0; a && j < 12; a = a.parent, j++) { if (!a.data) continue; if (!lg && a.nodeName === 'MG' && typeof a.data.NA === 'string') lg = a.data.NA; if (!out.mem.key && a.nodeName === 'CL' && typeof a.data.IT === 'string') out.mem.key = a.data.IT.slice(0, 120); }
    out.mem.rows.push([fi, String(st.data.NA || '').slice(0, 160), String(st.data.N2 || '').slice(0, 160), String(st.data.BC || '').slice(0, 14), lg.slice(0, 120)]); if (out.mem.rows.length >= 400) break; } } catch (_) {} }
// Katalóg líg zo záložky „Súťaže“ futbalu: [región, názov, číslo ligy] – adresy stránok líg, ktoré má stránka v pamäti.
if (o.catalog && main) { out.catalog = []; try { const seen = new Set(); let fk = '';
  const visit = (v, depth) => { if (!v || typeof v !== 'object' || !v.nodeName || !v.data || seen.has(v) || depth > 12 || out.catalog.length >= 600) return; seen.add(v);
    const lines = o.catalog === 'hockey' ? '17' : o.catalog === 'volleyball' ? '91' : '';
    const m = typeof v.data.PD === 'string' && (lines ? new RegExp('^#AC#B' + lines + '#C(\\\\d{1,12})#D48#E(\\\\d{1,9})#F(\\\\d{1,4})#$') : o.catalog === 'tennis' ? /^#AC#B13#C1#D1002#E(\\d{1,12})#F1#G83#$/ : /^#AC#B1#C1#D1002#E(\\d{1,12})#G40#$/).exec(v.data.PD);
    // hokej / volejbal: štvrtý údaj = adresa stránky súťaže (zvyšok adresy sa pri súťažiach líši)
    if (m) out.catalog.push([String((v.parent && v.parent.data && v.parent.data.NA) || '').slice(0, 60), String(v.data.NA || '').slice(0, 120), m[1], ...(lines ? ['/AC/B' + lines + '/C' + m[1] + '/D48/E' + m[2] + '/F' + m[3] + '/'] : [])]);
    for (const c of (v._actualChildren || [])) visit(c, depth + 1); if (v.parent) visit(v.parent, depth + 1); };
  for (const el of main.querySelectorAll('*')) { if (!fk) fk = Object.keys(el).find(k => k.startsWith('__reactFiber$')) || ''; let f = fk && el[fk];
    for (let i = 0; f && i < 4; i++, f = f.return) { const p = f.memoizedProps; if (!p || typeof p !== 'object') continue; for (const k in p) { const v = p[k]; if (v && typeof v === 'object' && v.nodeName && v.data) visit(v, 0); } } } } catch (_) {} }
out.prev = [...prev].slice(-1200);
return JSON.stringify(out); })()`;
}

// Čo ísť čítať. Dve karty („fast“ = overenia tipov + detaily, „lists“ = zoznamy, vo voľnom čase detaily) si cez
// `inflight` nikdy nevezmú ten istý cieľ.
export class Planner {
  constructor(getPlan, now) {
    this.getPlan = getPlan; this.now = now; this.visited = new Map(); this.listVisited = new Map();
    this.verifyTried = new Map(); this.inflight = new Set(); this.count = 0;
    this.gone = new Map(); this.noAsian = new Map();      // zápas / ázijský handicap na Bet365 nie je -> načas neskúšať
    this.mode = {foreignAt: 0, nativeAt: 0, since: 0};     // kedy stránky naposledy ukázali oklieštený (cudzojazyčný) / plný obsah – spoločné pre všetky karty
  }
  // Stránky hlásia, aký obsah Bet365 práve vracia (pozri `foreign`/`native` v readExpression).
  note(r) {
    if (!r) return;
    if (typeof r.loggedOut === 'boolean') { const m = this.mode; if (r.loggedOut) m.outAt = this.now(); else m.inAt = this.now(); }
    const n = this.now(), was = this.degraded();
    if (r.foreign) this.mode.foreignAt = n; else if (r.native) this.mode.nativeAt = n; else return;
    // Niektoré stránky (napr. prehľady oblastí) prídu v jazyku účtu aj počas oklieštěného obsahu (naživo 11. 11.) -> nerozhoduje
    // posledná stránka, ale podiel za posledných 16 jasných stránok.
    (this.mode.samples = this.mode.samples || []).push([n, r.foreign ? 1 : 0]); if (this.mode.samples.length > 16) this.mode.samples.shift();
    if (this.degraded() === was) return;
    this.mode.since = n;
    // Návrat plného obsahu: čo sa medzitým zapísalo ako „nie je“ (zápas, ázijské stávky), overiť hneď znova – plný obsah býva krátko.
    if (was) { this.gone.clear(); this.noAsian.clear(); }
  }
  // Oklieštený režim: posledný jasný znak (do 10 min) bol cudzojazyčný obsah. Vtedy „zápas nie je k dispozícii“ ani „bez ázijských
  // stávok“ nič nehovorí o skutočnej ponuke Bet365 -> nehlásiť serveru, nezapisovať dlhé čakanie, skúsiť o pár minút znova.
  // Okno je odhlásené: posledná stránka (do 5 min) mala v lište tlačidlo prihlásenia.
  loggedOut() { const m = this.mode; return !!m.outAt && m.outAt >= (m.inAt || 0) && this.now() - m.outAt < 300; }
  degraded() { if (this.loggedOut()) return true; const n = this.now(), s = (this.mode.samples || []).filter(x => n - x[0] < 600), f = s.filter(x => x[1]).length; return f >= 1 && f * 4 >= s.length; }
  defer(id, sec) { this.gone.set(id, {n: (this.gone.get(id) || {}).n || 0, until: this.now() + sec}); }
  b() { return this.getPlan()?.bet365 || {}; }
  lists() { const l = this.b().lists; return Array.isArray(l) ? [...new Set(l.filter(listOk))].slice(0, 40) : []; }
  period() { const p = this.b().list_period; return Number.isInteger(p) && p > 0 && p < 100000 ? p : 2002; }
  listSec() { const v = Number(this.b().list_sec); return Number.isFinite(v) ? Math.min(3600, Math.max(30, v)) : 120; }
  verifies() {
    const v = this.b().verify, n = this.now();
    return (Array.isArray(v) ? v : []).filter(t => safeTarget(t) && Number.isFinite(t.verify_at) && n - t.verify_at <= 60 && t.start > n).slice(0, 10);
  }
  pendingVerify() {
    return this.verifies().find(t => !this.inflight.has(t.event_id) && (this.visited.get(t.event_id) || 0) < t.verify_at
      && (this.verifyTried.get(t.event_id) || 0) < t.verify_at);
  }
  details() {
    const n = this.now(), seen = new Set();
    return (Array.isArray(this.b().targets) ? this.b().targets : [])
      .filter(t => safeTarget(t) && t.start > n && t.start <= n + 168 * 3600 && !seen.has(t.event_id) && seen.add(t.event_id));
  }
  total() { return this.details().length; }
  phase(t) { return t.markets.some(k => !k.startsWith('ah_')) ? 'main' : 'asian'; }
  // Čo na Bet365 nie je, neskúšame stále dokola: 30 min, pri opakovaní 60, najviac 120 min. Overenie tipu ide vždy.
  miss(map, id) { const n = Math.min(4, ((map.get(id) || {}).n || 0) + 1); map.set(id, {n, until: this.now() + 1800 * Math.min(4, 2 ** (n - 1))}); }
  found(map, id) { map.delete(id); }
  off(map, id) { const m = map.get(id); return !!m && m.until > this.now(); }
  asianOff(t) { return this.off(this.noAsian, t.event_id); }
  skipDetail(t) { return this.off(this.gone, t.event_id) || (this.phase(t) === 'asian' && this.asianOff(t)); }
  next(lane) {
    const n = this.now(), v = this.pendingVerify();
    if (v) { this.verifyTried.set(v.event_id, n); return this.take({kind: 'verify', target: v, phase: this.phase(v)}); }
    const lists = this.lists(), sec = this.listSec();
    // Zoznamy berú karty „lists“ a „detail3“. Futbalový zoznam sa načíta raz (1/X/2) a ďalšie trhy (góly, obidva skórujú,
    // dvojitá šanca) sa prepnú klikom na záložku trhu v tej istej stránke – priama adresa s iným trhom nefunguje (naživo 11. 11.).
    if (lane === 'lists' || lane === 'detail3') {
      const extra = this.b().list_markets;
      const markets = (Array.isArray(extra) ? extra : LIST_MARKETS).filter(m => m !== 'h2h' && LIST_MARKETS.includes(m));
      const due = lists.filter(id => !this.inflight.has(id) && n - (this.listVisited.get(id) || 0) >= sec)
        .sort((a, b) => (this.listVisited.get(a) || 0) - (this.listVisited.get(b) || 0))[0];
      if (due) return this.take({kind: 'list', target: due, markets: due[0] === 'T' ? [] : markets});
    }
    // Návštevy sú férové v rámci priority; každá štvrtá ide podľa času poslednej návštevy bez ohľadu na prioritu.
    const fair = this.count % 4 === 3;
    const due = this.details().filter(t => !this.inflight.has(t.event_id) && n - (this.visited.get(t.event_id) || 0) >= 90 && !this.skipDetail(t))
      .sort((a, b) => (fair ? 0 : (a.priority ?? 2) - (b.priority ?? 2)) || (this.visited.get(a.event_id) || 0) - (this.visited.get(b.event_id) || 0)
        || (a.priority ?? 2) - (b.priority ?? 2) || a.start - b.start || a.event_id.localeCompare(b.event_id));
    return due.length ? this.take({kind: 'detail', target: due[0], phase: this.phase(due[0])}) : null;
  }
  key(job) { return typeof job.target === 'string' ? job.target : job.target.event_id; }
  take(job) { this.inflight.add(this.key(job)); return job; }
  finish(job, status) {
    this.inflight.delete(this.key(job));
    // `denied` (plán/miestny zákaz) návštevu neprerušuje kvôli karte, ale tiež nie je dokončená: čakajúce overenie
    // sa musí skúsiť znova, keď brána povolí zber (inak by ostalo navždy „vyriešené“ bez jedinej požiadavky).
    if (status === 'preempted' || status === 'closed' || status === 'denied') { if (job.kind === 'verify') this.verifyTried.delete(job.target.event_id); return; }
    this.count++;
    // Zoznam, ktorý Bet365 neukázal (skončený turnaj, prázdna oblasť), skúsiť znova až o 10 min – nie každé kolo.
    if (job.kind === 'list') this.listVisited.set(this.key(job), this.now() + (status === 'skip' || status === 'fail' ? Math.max(0, 600 - this.listSec()) : 0)); else this.visited.set(job.target.event_id, this.now());
    for (const m of [this.visited, this.verifyTried, this.gone, this.noAsian]) while (m.size > 3000) m.delete(m.keys().next().value);
  }
}

// ---- Nezávislý režim (config.json: "standalone": true) ---------------------------------------------------------------
// Plán si automat zostaví sám, server netreba: katalóg líg (záložka „Súťaže“ futbalu, 1 stránka = ~200 líg s číslami)
// -> stránky líg E<číslo> (všetky zápasy ligy s 1/X/2 a ďalšími trhmi; čísla zápasov a začiatky z pamäte stránky)
// -> detaily zápasov podľa času začiatku. Tempo sa nemení (rovnaký počet stránok za minútu), mení sa len to, ČO sa číta.
// Zo servera sa berú iba overenia tipov, keď je jeho plán čerstvý (majú prednosť); bez servera zber pokračuje.
const bcTime = s => { const m = /^(\d{4})(\d\d)(\d\d)(\d\d)(\d\d)(\d\d)$/.exec(s || ''); return m ? Date.UTC(+m[1], m[2] - 1, +m[3], +m[4], +m[5], +m[6]) / 1000 : 0; };
// Prehľady oblastí futbalu (J<číslo>): 1 Spojené kráľovstvo, 3 UEFA, 5 medzištátne, 6 Taliansko, 7 Nemecko, 8 Španielsko, 12 Amerika,
// 13 zvyšok sveta, 15 Francúzsko, 17 Európa, 18 Austrália (99 = Top ligy – duplicitné, 20 = Esoccer). Veľa menších líg nemá vlastnú
// stránku ligy a je len v prehľade oblasti: tam je otvorených prvých 5 líg, ostatné sú zbalené a NErozbaľujú sa (ochrana Bet365).
// Adresou sa dajú otvoriť dve zobrazenia (naživo 11. 11. 2026): bežné („Midweek“ – kód F sa ignoruje) a s /I1/ „najbližších
// 12 hodín“, kde sú otvorené ligy, v ktorých sa hrá čoskoro. Iné hodnoty I (3 h, 24 h, víkend) adresou nejdú.
export const REGIONS = ['1', '3', '5', '6', '7', '8', '12', '13', '15', '17', '18'];
// Katalóg líg / turnajov každého športu: záložka „Súťaže“ (…/K^5/). prefix = písmeno zoznamu (E futbalová liga, T tenisový turnaj),
// min = najmenší počet položiek, pri ktorom sa katalóg berie ako úplný. Tenis overený naživo 11. 11. 2026 (84 turnajov).
export const CATALOGS = {soccer: {url: ORIGIN + '/AS/B1/K^5/', prefix: 'E', min: 20}, tennis: {url: ORIGIN + '/AS/B13/K^5/', prefix: 'T', min: 5},
  hockey: {url: ORIGIN + '/AS/B17/K^5/', prefix: 'H', min: 3}, volleyball: {url: ORIGIN + '/AS/B91/K^5/', prefix: 'V', min: 3}};
const SPORT_OF = Object.fromEntries(Object.entries(CATALOGS).map(([s, c]) => [c.prefix, s]));
export const regionRoute = (id, view) => ORIGIN + '/AC/B1/C1/D1002/G40/J' + id + (view === 'near' ? '/I1' : '') + '/Q1/F^2002/';
const VIEW_SEC = {near: 240, mid: 480};
const numId = v => typeof v === 'string' && /^\d{1,12}$/.test(v);
export const STANDALONE_MARKETS = ['h2h', 'totals_2.5', 'ah_-0.5'];      // 'ah_' = po hlavnej stránke aj záložka ázijských stávok
// Podiel času medzi zoznamami podľa toho, koľko tipov šport dáva (tabuľka používateľa 11. 11.: tenis 29 %, futbal 1X2 7 %).
// Naživo 12. 11.: 56 turnajov sa čítalo raz za ~14 min, server drží kurz zo zoznamu 700 s -> časť tenisu stále vypadávala.
const LIST_WEIGHT = {T: 2.5, H: 1.5, V: 1.5};
const ALONE_SEC = 6 * 3600;       // súťaž / zápas, ktorý nemá žiadna iná stávkovka: znova až o 6 h
export class StandalonePlanner extends Planner {
  constructor(getPlan, now, o = {}) {
    super(getPlan, now);
    // detailHours: detaily len pre zápasy do toľkých hodín; emptySec: ako často znova skúsiť ligu bez zápasov; skip: regióny/ligy mimo záujmu
    // sports: ktoré športy zbierať (futbal = stránky líg + prehľady oblastí + detaily; tenis = stránky turnajov s víťazom zápasu)
    this.o = {detailHours: 48, marketHours: 72, catalogSec: 3600, emptySec: 2700, skip: 'esoccer|virtu', markets: ['totals', 'btts', 'dc'], serverTargets: false, sports: ['soccer'], ...o};
    this.leagues = new Map();        // zoznam ligy/turnaja ('E<číslo>' futbal, 'T<číslo>' tenis) -> {lid, name, region, state: 'new'|'ok'|'empty', next: začiatok najbližšieho zápasu, visited, n, hold}
    this.fixtures = new Map();       // číslo futbalového zápasu -> {event_id, home, away, start, comp, seen}
    this.regions = new Map();        // 'číslo oblasti|zobrazenie' -> {id, view, visited, hold, no}
    for (const id of Array.isArray(this.o.regions) ? this.o.regions : (this.o.sports.includes('soccer') ? REGIONS : [])) if (numId(String(id))) for (const view of ['near', 'mid']) this.regions.set(id + '|' + view, {id: String(id), view, visited: 0, hold: 0});
    this.merged = new Map();         // 'J12|h2h' -> {near: riadky, mid: riadky} – posledné riadky každého zobrazenia (na zlúčené odoslanie)
    this.cat = new Map(this.o.sports.filter(s => CATALOGS[s]).map(s => [s, {at: 0, tried: 0}]));       // katalóg líg každého športu: kedy načítaný / skúšaný
    this.changed = 0; this.born = now(); this.hint = new Map(); this.listHint = new Map();       // číslo zápasu -> {p: priorita z plánu servera, at}; zoznam -> {paired, hot, alone, at}
    if (this.o.hints === undefined) this.o.hints = true;
  }
  get catalogAt() { return (this.cat.get('soccer') || {at: 0}).at; }
  set catalogAt(v) { const c = this.cat.get('soccer'); if (c) c.at = v; }
  b() { const p = this.getPlan(); return freshPlan(p, this.now()) ? p.bet365 : {}; }
  period() { return 2002; }
  setCatalog(rows, sport = 'soccer') {
    const C = CATALOGS[sport], c = this.cat.get(sport);
    if (!C || !c) return false;
    const n = this.now(), skip = new RegExp(this.o.skip, 'i'), ids = new Map();
    for (const row of Array.isArray(rows) ? rows : []) {
      const [region, name, id, route] = Array.isArray(row) ? row : [];
      const lines = C.prefix === 'H' || C.prefix === 'V';       // hokej / volejbal: adresa stránky súťaže je súčasť katalógu
      if (lines && !(typeof route === 'string' && LINES_RE.test(route))) continue;
      if (numId(id) && typeof name === 'string' && !skip.test(String(region)) && !skip.test(name)) ids.set(C.prefix + id, [String(region || ''), name, lines ? route : '']);
    }
    if (ids.size < C.min) return false;        // neúplný katalóg (stránka sa nedokreslila): nič nemeniť, skúsiť znova
    for (const [lid, [region, name, route]] of ids) {
      const l = this.leagues.get(lid);
      if (l) { l.name = name; l.region = region; if (route) l.route = route; }
      else this.leagues.set(lid, {lid, name, region, state: 'new', next: 0, visited: 0, n: 0, hold: 0, added: n, ...(route ? {route} : {})});
    }
    for (const [lid, l] of this.leagues) if (lid[0] === C.prefix && !ids.has(lid) && l.state !== 'ok') this.leagues.delete(lid);       // liga z ponuky zmizla
    c.at = this.changed = n;
    return true;
  }
  // Výsledok stránky ligy / turnaja / prehľadu oblasti: riadky zoznamu (text stránky) + zápasy z pamäte stránky (čísla, začiatky).
  observeList(lid, list, mem) {
    if (typeof lid !== 'string' || !/^[EJTHV]\d{1,12}$/.test(lid)) return;
    const n = this.now(), id = lid.slice(1), league = lid[0] !== 'J', soccer = lid[0] === 'E' || lid[0] === 'J';       // detaily zápasov len pri futbale
    const rows = list && Array.isArray(list.rows) ? list.rows.length : 0;
    let next = 0, known = 0;
    for (const row of (mem && Array.isArray(mem.rows) ? mem.rows : [])) {
      const [fi, home, away, bc] = Array.isArray(row) ? row : [], start = bcTime(bc);
      if (!numId(fi) || !start || typeof home !== 'string' || typeof away !== 'string') continue;
      known++;
      if (start > n && (!next || start < next)) next = start;
      if (!soccer) continue;        // tenis: víťaz zápasu je už v zozname turnaja, detail netreba
      const old = this.fixtures.get(fi);
      this.fixtures.set(fi, {event_id: fi, home, away, start, comp: lid[0] === 'E' ? id : (old && old.comp) || '', seen: n, first: (old && old.first) || n});
    }
    // zápasy, ktoré sa už začali alebo ich 6 h žiadna stránka neukázala, zabudnúť
    for (const [fi, f] of this.fixtures) if (f.start < n - 600 || n - f.seen > 6 * 3600) this.fixtures.delete(fi);
    this.changed = n;
    if (!league) return;        // prehľad oblasti: len zápasy (ligy v ňom nemajú čísla)
    const l = this.leagues.get(lid) || {lid, name: '', region: '', state: 'new', next: 0, visited: 0, n: 0, hold: 0};
    this.leagues.set(lid, l);
    l.n = Math.max(rows, known); l.state = l.n ? 'ok' : 'empty';
    // Začiatok najbližšieho zápasu určuje, ako často ligu čítať. Všetky známe zápasy sa už hrajú (naživo) -> ako vzdialená liga;
    // pamäť stránky nič nedala, ale riadky sú -> začiatky nepoznáme, brať ako „hrá sa do 24 h“.
    l.next = next || (known ? n + 80 * 3600 : l.n ? n + 12 * 3600 : 0);
    if (!l.name && rows && typeof list.rows[0].league === 'string') l.name = list.rows[0].league;
  }
  // Server drží pre zoznam (J…, trh) len najnovšiu snímku, takže dve zobrazenia tej istej oblasti by sa navzájom prepisovali.
  // Odosiela sa preto zlúčenie: čerstvé riadky (≤ 300 s) oboch zobrazení, každý riadok so svojím časom videnia. Rovnaký zápas
  // v oboch zobrazeniach nevadí – server berie novší. Skupiny druhého zobrazenia majú posunuté číslo g (slúži len riadkom bez dňa).
  mergeList(job, market, list, now) {
    if (!job.view || !list || !Array.isArray(list.rows)) return list;
    const key = job.target + '|' + market, store = this.merged.get(key) || {};
    store[job.view] = list.rows;
    this.merged.set(key, store);
    const rows = [...list.rows];
    for (const [view, other] of Object.entries(store)) if (view !== job.view)
      for (const r of other) if (now - r.observed_at <= 300 && rows.length < 400) rows.push({...r, g: Math.min(500, (Number(r.g) || 0) + 200)});
    return {...list, rows};
  }
  // Ako často ligu obnoviť: podľa najbližšieho zápasu. Ligu bez zápasov len občas (či nepribudli).
  every(l, n) {
    // Prázdna súťaž: futbal raz za emptySec, tenis / hokej / volejbal raz za 15 min. Meranie pokrytia 12. 11. 2026: turnaje a ligy
    // označené ako prázdne (často len kvôli oklieštenému obsahu) sa znova skúšali až po 2–3 h, hoci v nich medzitým zápasy pribudli
    // (UTR Pro, NCAA volejbal, švédsky a nemecký hokej…) – serveru preto chýbalo 206 tenisových a 63 hokejových zápasov.
    if (l.state === 'empty') return l.lid[0] === 'E' ? this.o.emptySec : Math.min(this.o.emptySec, 900);
    const h = (l.next - n) / 3600;
    // Podľa času do najbližšieho zápasu súťaže (používateľ 12. 11.: blízke často, vzdialené zriedka). Server berie kurz zo zoznamu
    // do 3 h najviac 5 min, do 12 h 700 s, ďalej 30 min (bet365_chrome.list_age_limit) – tempo je vždy pod týmito hranicami.
    const base = h < 1 ? 90 : h < 3 ? 150 : h < 6 ? 300 : h < 12 ? 480 : h < 24 ? 900 : h < 72 ? 1500 : 3600;
    // Nápoveď servera k zoznamu (používateľ 12. 11.: „potrebujeme aktuálne kurzy“ -> čítať menej vecí, ale častejšie):
    // zápas blízko surebetu -> zoznam každých 75 s; žiadny zápas zoznamu nemá iná stávkovka (padel, čínska liga v čínštine,
    // exotický futbal) -> raz za hodinu. Bez nápovede bežné tempo.
    // Používateľ 12. 11.: „také daj rovno preč“ – súťaž, ktorej zápasy nemá žiadna iná stávkovka, sa číta len raz za 6 h
    // (kontrola, či ju medzičasom niekto nepridal). Zapamätá sa to aj bez čerstvej nápovede (inak by sa po vypršaní nápovede
    // začala znova čítať naplno a o chvíľu zasa vyradila).
    const hint = this.o.hints ? this.listHint.get(l.lid) : null, fresh = hint && n - hint.at <= 7200;
    if (fresh && hint.hot > 0) return Math.min(base, 75);
    if (this.o.hints && l.aloneAt && n - l.aloneAt < ALONE_SEC && !(fresh && hint.paired > 0)) return Math.max(base, ALONE_SEC);
    return base;
  }
  target(f) { return {event_id: f.event_id, home: f.home, away: f.away, start: f.start, markets: STANDALONE_MARKETS, priority: 1}; }
  details() { const n = this.now(), max = n + this.o.detailHours * 3600; return [...this.fixtures.values()].filter(f => f.start > n && f.start <= max).map(f => this.target(f)); }
  next(lane) {
    const n = this.now(), v = this.pendingVerify();
    if (v) { this.verifyTried.set(v.event_id, n); return this.take({kind: 'verify', target: v, phase: this.phase(v)}); }
    const listLane = lane === 'lists' || lane === 'detail3';
    // Katalóg líg každého športu: raz za catalogSec (po neúspechu najskôr o 2 min); číta ho len karta so zoznamami.
    if (listLane) for (const [sport, c] of this.cat) {
      const target = sport === 'soccer' ? 'catalog' : 'catalog:' + sport;
      if (this.inflight.has(target) || n - c.tried < 120 || (c.at && n - c.at < this.o.catalogSec)) continue;
      c.tried = n;
      return this.take({kind: 'catalog', target, sport, url: CATALOGS[sport].url});
    }
    // „Najviac po termíne“ prvé: skóre = čas od poslednej návštevy / želaný interval; pod 1 ešte nie je na rade.
    // Zoznamy: stránky líg / turnajov z katalógu. Nová liga má 1,5 – prvý prechod katalógom nezdrží obnovu horúcich líg.
    let L = null, sL = 0;
    for (const l of this.leagues.values()) {
      if (this.inflight.has(l.lid) || l.hold > n) continue;
      // Nová liga čaká čoraz naliehavejšie (inak by ju pri plnej vyťaženosti navždy predbiehali už čítané – kontrola kódu 11. 11.).
      // Nová súťaž sa číta prednostne (jedna stránka, potom už vieme, či a kedy sa v nej hrá) – naživo 11. 11. pri plnom vyťažení
      // 45 nových súťaží hokeja/volejbalu 6 minút neprišlo na rad. Tenis (29 % tipov) má miernu prednosť pred ostatnými zoznamami.
      const s = l.state === 'new' ? 3 + Math.max(0, n - (l.added || n)) / 600 : (n - l.visited) / this.every(l, n) * (LIST_WEIGHT[l.lid[0]] || 1);
      // Skúšanie prázdnej súťaže nesmie predbehnúť skutočnú prácu: po dlhšej prestávke (noc, pauza) mali desiatky prázdnych súťaží
      // obrovské skóre a detaily zápasov sa 10 minút nedostali na rad (naživo 12. 11.). Strop 1,2 = idú, keď nič naliehavejšie nie je.
      const sc = l.state === 'empty' ? Math.min(s, 1.2) : s;
      if (sc <= sL) continue;
      // Ďalšie trhy (góly, obidva skórujú, dvojitá šanca) Bet365 v zozname futbalovej ligy ponúka len pri blízkych zápasoch: skúšať
      // ich iba keď sa v lige hrá do marketHours a trh tam pri poslednej návšteve nechýbal (inak hodinu neskúšať). Tenis: len víťaz.
      const near = l.lid[0] === 'E' && l.state === 'ok' && l.next - n < this.o.marketHours * 3600;
      if ((l.lid[0] === 'H' || l.lid[0] === 'V') && !l.route) continue;       // bez adresy z katalógu stránku súťaže nevieme otvoriť
      // Hokej: po hlavnej stránke (víťaz a góly s predĺžením) aj záložka „3 možnosti“ = výsledok v riadnom čase – len ten sa dá
      // porovnať s Tipsportom, Niké a Fortunou (backtest 11. 11.: 15 spoločných zápasov, 0 spoločných trhov).
      const extra = l.lid[0] === 'H' && l.state === 'ok' ? ['regtime'] : near ? this.o.markets : [];
      L = {kind: 'list', target: l.lid, ...(l.route ? {url: ORIGIN + l.route} : {}), markets: extra.filter(m => !(l.no && l.no[m] > n))}; sL = sc;
    }
    // Prehľady oblastí: „najbližších 12 hodín“ častejšie (aj s ďalšími trhmi), bežné zobrazenie redšie.
    for (const r of this.regions.values()) {
      if (this.inflight.has('J' + r.id) || r.hold > n) continue;
      const s = r.visited ? (n - r.visited) / VIEW_SEC[r.view] : (r.view === 'near' ? 2 : 1.6) + Math.max(0, n - this.born) / 1800;
      if (s <= sL) continue;
      L = {kind: 'list', target: 'J' + r.id, view: r.view, url: regionRoute(r.id, r.view), markets: r.view === 'near' ? this.o.markets.filter(m => !(r.no && r.no[m] > n)) : []}; sL = s;
    }
    // Používateľ 11. 11. 2026: „neriadime sa serverom, robíme vlastný zberač“ -> zoznamy a zápasy, ktoré si žiada server, sa berú
    // len pri serverTargets (config.json "server_targets": true). Overenie tipu pred odoslaním (verify) ide vždy.
    const sec = this.listSec();
    for (const id of this.o.serverTargets ? this.lists() : []) {
      if (id[0] !== 'T' || this.inflight.has(id) || this.leagues.has(id)) continue;       // turnaj z vlastného katalógu sa už číta
      const s = (n - (this.listVisited.get(id) || 0)) / sec;
      if (s > sL) { L = {kind: 'list', target: id, markets: []}; sL = s; }
    }
    // Detaily: vlastné zápasy do detailHours (čím skôr sa hrá, tým častejšie) + zápasy, ktoré si práve žiada server
    // (blízko surebetu; aj tenis/volejbal) – tie majú kratší interval, takže dostanú prednosť.
    // Meranie pokrytia 12. 11. 2026: 73 zo 137 futbalových zápasov Bet365 nemala žiadna iná stávkovka (India, Filipíny, čínska U20…),
    // a predsa dostávali detaily rovnako často ako zápasy, kde surebet môže vzniknúť. Server v pláne posiela pri známych zápasoch
    // prioritu – zapamätá sa (2 h) a určuje len TEMPO detailov; čo čítať, si zberač ďalej hľadá sám.
    if (this.o.hints) { const lh = this.b().list_hints; if (lh && typeof lh === 'object') for (const k in lh) { const v = lh[k]; if (!v || typeof v !== 'object') continue; if (/^[ETHVJ]\d{1,12}$/.test(k) && Number.isInteger(v.paired) && Number.isInteger(v.hot) && Number.isInteger(v.alone)) this.listHint.set(k, {paired: v.paired, hot: v.hot, alone: v.alone, at: n}); const l = this.leagues.get(k); if (l) { if (v.paired > 0) delete l.aloneAt; else if (v.alone > 0 && !l.aloneAt) { l.aloneAt = n; this.changed = n; } } } }
    if (this.o.hints) { const ts = this.b().targets; for (const t of Array.isArray(ts) ? ts : []) if (t && numId(t.event_id) && Number.isInteger(t.priority)) this.hint.set(t.event_id, {p: t.priority, at: n}); if (this.hint.size > 4000) for (const [k, v] of this.hint) if (n - v.at > 7200) this.hint.delete(k); }
    const cand = new Map(), max = n + this.o.detailHours * 3600;
    for (const f of this.fixtures.values()) {
      if (f.start <= n || f.start > max) continue;
      const h = (f.start - n) / 3600;
      let every = h < 1 ? 150 : h < 3 ? 300 : h < 6 ? 480 : h < 12 ? 720 : 870;       // detail platí na serveri 900 s
      // Nápoveď servera (len poradie, nie zoznam práce): 0 = blízko surebetu -> častejšie, 2 = zápas nemá žiadna iná stávkovka
      // -> stačí raz za hodinu. Bez nápovede (plán chýba, zápas server ešte nepozná) ide zápas bežným tempom.
      const hint = this.o.hints ? this.hint.get(f.event_id) : null, p = hint && n - hint.at < 7200 ? hint.p : 1;
      if (p >= 2) every = Math.max(every, ALONE_SEC); else if (p <= 0) every = Math.min(every, 180);
      cand.set(f.event_id, {t: this.target(f), first: f.first, every});
    }
    for (const t of this.o.serverTargets ? super.details() : []) {
      const every = [120, 240][t.priority ?? 2] || 480, c = cand.get(t.event_id);
      cand.set(t.event_id, {t, every: c ? Math.min(c.every, every) : every});
    }
    let D = null, sD = 0;
    for (const [id, c] of cand) {
      if (this.inflight.has(id) || this.skipDetail(c.t)) continue;
      const last = this.visited.get(id) || 0;
      const s = last ? (n - last) / c.every : 2 + 1 / (1 + Math.max(0, (c.t.start - n) / 3600)) + Math.max(0, n - (c.first || n)) / 1800;       // nový zápas: prednosť, skôr začínajúce prvé; čakajúci čoraz naliehavejší
      if (s > sD) { D = c.t; sD = s; }
    }
    // Každá piata voľba karty so zoznamami patrí najdlhšie neskúšanej prázdnej súťaži (ak jej už vypršal čas). So stropom skóre
    // sa pri plnom vyťažení neskúšali vôbec – naživo 12. 11.: Challenger Orleans s 5 zápasmi „prázdny“ 164 minút.
    if (listLane && this.count % 5 === 0) {
      let E = null, eAge = 0;
      for (const l of this.leagues.values()) { if (l.state !== 'empty' || this.inflight.has(l.lid) || l.hold > n) continue; if ((l.lid[0] === 'H' || l.lid[0] === 'V') && !l.route) continue;
        const ev = this.every(l, n), a = (n - l.visited) / ev * (LIST_WEIGHT[l.lid[0]] || 1); if (n - l.visited >= ev && a > eAge) { E = l; eAge = a; } }
      if (E) return this.take({kind: 'list', target: E.lid, ...(E.route ? {url: ORIGIN + E.route} : {}), markets: []});
    }
    if (sL < 1) L = null;
    if (sD < 1) D = null;
    // Karty so zoznamami („lists“, „detail3“) berú zoznam, ostatné detail (váha 3) – iba trikrát naliehavejšia práca druhého
    // druhu ich preberie. Naživo 11. 11.: s váhou 1,5 zápasy zo servera (všetky „nové“ po štarte) nepustili ligy k slovu.
    const wL = listLane ? 3 : 1, wD = listLane ? 1 : 3;
    if (L && (!D || sL * wL >= sD * wD)) return this.take(L);
    return D ? this.take({kind: 'detail', target: D, phase: this.phase(D)}) : null;
  }
  finish(job, status, res) {
    this.inflight.delete(this.key(job));
    // `denied` = zákaz prišiel počas behu (nič sa nečítalo): nie je to neúspešná návšteva, liga sa preto neodkladá
    // o 5 min a čakajúce overenie sa skúsi znova, keď brána zber povolí.
    if (status === 'preempted' || status === 'closed' || status === 'denied') { if (job.kind === 'verify') this.verifyTried.delete(job.target.event_id); return; }
    this.count++;
    const n = this.now();
    if (job.kind === 'catalog') return;
    if (job.kind === 'list') {
      if (job.view) {       // prehľad oblasti: prázdne zobrazenie (v oblasti sa teraz nehrá) je v poriadku, nenačítaná stránka čaká 5 min
        const r = this.regions.get(job.target.slice(1) + '|' + job.view);
        if (!r) return;
        r.visited = n;
        if (status !== 'done' && !/nie je dostupný/.test((res && res.reason) || '')) r.hold = n + 300;
        else if (status === 'done' && res && res.extra) for (const m of job.markets || []) if (!(m in res.extra)) (r.no = r.no || {})[m] = n + 900;
        return;
      }
      const l = this.leagues.get(job.target);
      if (!l) { this.listVisited.set(job.target, n + (status === 'done' ? 0 : Math.max(0, 600 - this.listSec()))); return; }      // zoznam zo servera (server_targets)
      l.visited = n;
      // Súťaž, ktorá zápasy mala, sa po JEDNOM „nie je dostupný“ nevyradí – skúsi sa o 2 min znova; prázdna je až po dvoch za sebou.
      const gone = status === 'skip' && /nie je dostupný/.test((res && res.reason) || '');
      l.miss = gone ? (l.miss || 0) + 1 : 0;
      if (gone && l.state === 'ok' && l.miss < 2) { l.hold = n + 120; this.changed = n; return; }
      // Oklieštený obsah ligy skrýva: liga, ktorá zápasy mala, ostáva (skúsiť o 5 min); nová sa skúsi znova o 20 min, nie o 90.
      if (status === 'skip' && /nie je dostupný/.test((res && res.reason) || '') && this.degraded()) { if (l.state === 'ok') l.hold = n + 300; else { l.state = 'empty'; l.next = 0; l.n = 0; l.visited = n - Math.max(0, this.o.emptySec - 1200); } }
      else if (status === 'skip' && /nie je dostupný/.test((res && res.reason) || '')) { l.state = 'empty'; l.next = 0; l.n = 0; }       // Bet365: liga teraz nemá zápasy
      else if (status !== 'done') l.hold = n + 300;       // stránka sa nenačítala: skúsiť o 5 min, stav nemeniť
      else if (res && res.extra) for (const m of job.markets || []) if (!(m in res.extra)) (l.no = l.no || {})[m] = n + 900;       // trh, ktorý liga práve nemá
      this.changed = n;
      return;
    }
    this.visited.set(job.target.event_id, n);
    for (const m of [this.visited, this.verifyTried, this.gone, this.noAsian]) while (m.size > 3000) m.delete(m.keys().next().value);
  }
  stats() {
    const n = this.now(), s = {leagues: this.leagues.size, ok: 0, empty: 0, fresh: 0, tennis: 0, regions: this.regions.size, fixtures: this.fixtures.size, soon: 0};
    for (const l of this.leagues.values()) { if (l.state === 'ok') { s.ok++; if (l.lid[0] === 'T') s.tennis++; else if (l.lid[0] === 'H') s.hockey = (s.hockey || 0) + 1; else if (l.lid[0] === 'V') s.volleyball = (s.volleyball || 0) + 1; } else if (l.state === 'empty') s.empty++; else s.fresh++; }
    for (const f of this.fixtures.values()) if (f.start > n && f.start <= n + 24 * 3600) s.soon++;
    // nápoveď servera pri známych futbalových zápasoch do 24 h: koľko je blízko surebetu / má inú stávkovku / nemá nikoho
    s.list_hints = {hot: 0, paired: 0, alone: 0, unknown: 0};
    for (const l of this.leagues.values()) if (l.state === 'ok') { const h = this.listHint.get(l.lid); s.list_hints[!h || n - h.at > 7200 ? 'unknown' : h.hot > 0 ? 'hot' : h.paired > 0 ? 'paired' : 'alone']++; }
    s.hints = {hot: 0, paired: 0, alone: 0, unknown: 0};
    for (const f of this.fixtures.values()) if (f.start > n && f.start <= n + 24 * 3600) { const h = this.hint.get(f.event_id), p = h && n - h.at < 7200 ? h.p : null; s.hints[p == null ? 'unknown' : p <= 0 ? 'hot' : p === 1 ? 'paired' : 'alone']++; }
    // obsah Bet365: 'plný' / 'oklieštený' (anglický, bez menších líg a ázijských stávok) + odkedy (s)
    const m = this.mode; s.login = this.loggedOut() ? 'ODHLÁSENÝ – prihlás sa na Bet365 v okne automatu' : m.inAt ? 'prihlásený' : 'neznáme'; s.content = this.degraded() ? 'oklieštený' : m.nativeAt ? 'plný' : 'neznámy'; s.content_sec = m.since ? Math.round(n - m.since) : null;
    return s;
  }
  // Stav sa ukladá na disk, aby reštart programu nezačínal katalóg a ligy odznova.
  // `mode: 1` = zápisy „nie je“ vznikli už s rozpoznávaním oklieštěného obsahu (staršie súbory ich majú aj z neho -> nenačítať).
  dump() { return {v: 1, mode: 1, catalogs: Object.fromEntries([...this.cat].map(([k, c]) => [k, c.at])), leagues: [...this.leagues.values()], fixtures: [...this.fixtures.values()], gone: [...this.gone], noAsian: [...this.noAsian],
    // kedy sa čo naposledy čítalo – reštart programu (každá úprava súborov) inak všetko berie ako nikdy nevidené
    regions: [...this.regions].map(([k, r]) => [k, r.visited]), visited: [...this.visited].filter(([id]) => this.fixtures.has(id))}; }
  load(s) {
    if (!s || s.v !== 1) return;
    for (const [sport, c] of this.cat) c.at = Number((s.catalogs || {})[sport]) || (sport === 'soccer' ? Number(s.catalogAt) || 0 : 0);
    // Čo Bet365 nemá (zápas / ázijský handicap), sa po reštarte programu neskúša hneď znova.
    for (const [map, rows] of s.mode === 1 ? [[this.gone, s.gone], [this.noAsian, s.noAsian]] : []) for (const e of Array.isArray(rows) ? rows : [])
      if (Array.isArray(e) && numId(e[0]) && e[1] && Number.isFinite(e[1].until) && e[1].until > this.now()) map.set(e[0], {n: Math.min(4, Number(e[1].n) || 1), until: e[1].until});
    for (const l of Array.isArray(s.leagues) ? s.leagues : []) {
      const lid = l && (typeof l.lid === 'string' ? l.lid : numId(l.id) ? 'E' + l.id : '');       // starší súbor mal len číslo futbalovej ligy
      if (!/^[ETHV]\d{1,12}$/.test(lid) || !this.cat.has(SPORT_OF[lid[0]])) continue;
      this.leagues.set(lid, {lid, name: String(l.name || ''), region: String(l.region || ''), state: ['ok', 'empty'].includes(l.state) ? l.state : 'new',
        next: Number(l.next) || 0, visited: Number(l.visited) || 0, n: Number(l.n) || 0, hold: 0, ...(Number(l.aloneAt) > 0 ? {aloneAt: Number(l.aloneAt)} : {}), ...(typeof l.route === 'string' && LINES_RE.test(l.route) ? {route: l.route} : {})});
    }
    for (const f of Array.isArray(s.fixtures) ? s.fixtures : []) if (f && numId(f.event_id) && Number.isFinite(f.start))
      this.fixtures.set(f.event_id, {event_id: f.event_id, home: String(f.home || ''), away: String(f.away || ''), start: f.start, comp: String(f.comp || ''), seen: Number(f.seen) || 0, first: Number(f.first) || Number(f.seen) || 0});
    const n = this.now(), past = v => Number.isFinite(v) && v > 0 && v <= n;
    for (const e of Array.isArray(s.regions) ? s.regions : []) { const r = Array.isArray(e) && this.regions.get(e[0]); if (r && past(e[1])) r.visited = e[1]; }
    for (const e of Array.isArray(s.visited) ? s.visited : []) if (Array.isArray(e) && this.fixtures.has(e[0]) && past(e[1])) this.visited.set(e[0], e[1]);
  }
}

// Jedna návšteva stránky. d: {tab, domSrc, now(), sleep(ms), upload(item), period, preempt?()}.
// Vráti {status: 'done'|'skip'|'fail'|'blocked'|'denied'|'preempted'|'closed', reason?, rows?}.
// `blocked` = stránka sama žiada overenie (hlási sa bráne), `denied` = plán/miestny zákaz (bráne sa nehlási).
export const CATALOG_URL = CATALOGS.soccer.url;       // futbal -> záložka „Súťaže“ (všetky ligy)
// Zákaz (plán brány / miestny / ukončenie) sa kontroluje pred čakaním aj po ňom: počas čakania mohol prísť a stránka
// sa potom nesmie už ani čítať – `evaluate` vie kliknúť na záložku a rozbaliť trh, teda urobiť požiadavku kancelárii.
const deniedNow = d => !!(d.denied && d.denied());
export async function visit(job, d) {
  // Zákaz, ktorý prišiel počas behu (plán brány / miestny zákaz): nič neotvárať. Nie je to blokácia stránky.
  if (deniedNow(d)) return {status: 'denied'};
  const isList = job.kind === 'list', isCatalog = job.kind === 'catalog';
  const url = isCatalog ? (job.url || CATALOG_URL) : isList ? (job.url || listRoute(job.target, d.period)) : detailRoute(job.target, 'main');
  let went;
  try { went = await d.tab.navigate(url, () => deniedNow(d)); }
  catch (e) { return {status: d.tab.closed ? 'closed' : 'fail', reason: 'stránka sa neotvorila'}; }
  if (went === false) return {status: 'denied'};
  const entered = d.now();
  const res = isCatalog ? await visitCatalog(job, d, url, entered) : isList ? await visitList(job, d, url, entered) : await visitLoop(job, d, url, isList, entered);
  if (d.dump && res.status === 'done' && res.t && res.t.ah != null) {       // dočasná diagnostika: HTML záložiek na doplnenie čítačky
    try {
      await d.dump(job.target.event_id + '-asian');
      for (const [nm, re] of [['goals', 'góly|goals'], ['result', 'výsledok|result'], ['half', '1\\.\\/2\\. polčas|half']]) {
        if (deniedNow(d)) break;
        if (await d.tab.evaluate(tabExpression(re, 0)) !== 'clicked') continue;
        await d.sleep(1800); await d.dump(job.target.event_id + '-' + nm);
      }
      d.dumpDone && d.dumpDone();
    } catch (_) {}
  }
  if (d.shot && res.gone) { try { await d.shot((res.gone ? 'gone-' : 'noasian-') + job.target.event_id); } catch (_) {} }
  res.t = {...(res.t || {}), total: +(d.now() - entered).toFixed(2)};
  return res;
}
// Kliknutie na záložku „Asian Lines“ v detaile zápasu (len prepnutie záložky, nie kurz/tiket). Číslo záložky v adrese
// (I3, I9…) je pri každom zápase iné, preto sa nedá otvoriť adresou. n = koľký viditeľný kandidát.
export const tabExpression = (re, n) => `(() => { const main = document.querySelector('[role="main"]'); if (!main) return 'none';
let i = 0; for (const el of main.querySelectorAll('*')) { if (el.children.length) continue;
  if (!/^(${re})$/i.test((el.textContent || '').trim())) continue;
  const b = el.getBoundingClientRect(); if (!b.width || !b.height || b.top > 400) continue;
  if (i++ === ${Number(n) || 0}) { el.click(); return 'clicked'; } }
return i ? 'more' : 'none'; })()`;
export const asianTabExpression = n => tabExpression('asian lines|ázij\\S*(?: \\S+){0,2}', n);
const football = t => !/^(tennis|volleyball)$/.test(t.sport || '');
const sameEvent = (href, id) => { try { return decodeURIComponent(new URL(href).hash).includes('/E' + id + '/'); } catch (_) { return false; } };

// Katalóg líg (nezávislý režim): jedna stránka, z ktorej sa prečítajú čísla a názvy všetkých líg. Na server sa nič neposiela.
async function visitCatalog(job, d, url, entered) {
  const t = {};
  let n = -1, at = 0, last = [];
  for (;;) {
    if (deniedNow(d)) return {status: 'denied'};
    await d.sleep(500);
    if (deniedNow(d)) return {status: 'denied'};       // zákaz počas čakania: katalóg sa už nečíta
    const now = d.now(), age = now - entered;
    let r;
    try { r = JSON.parse(await d.tab.evaluate(readExpression(d.domSrc, {now, prev: [], catalog: job.sport || 'soccer'}))); }
    catch (e) {
      if (d.tab.closed) return {status: 'closed'};
      if (age >= 20) return {status: 'fail', reason: 'stránka neodpovedá'};
      continue;
    }
    if (r.blocked) return {status: 'blocked'};
    if (!matchesRoute(r.href, url)) {
      if (age >= 10) return {status: 'fail', reason: 'katalóg líg: karta ukazuje inú adresu'};
      continue;
    }
    if (t.route == null) t.route = +age.toFixed(2);
    const c = Array.isArray(r.catalog) ? r.catalog : [];
    if (c.length !== n) { n = c.length; at = now; last = c; }
    // Hotové, keď sa počet líg chvíľu nemení (stránka sa dokreslila).
    if (n > 0 && age >= 3 && now - at >= 1.5) {
      const ok = d.onCatalog ? d.onCatalog(last, job.sport || 'soccer') !== false : true;
      return ok ? {status: 'done', rows: n, t} : {status: 'skip', reason: 'katalóg líg je neúplný (' + n + ')', t};
    }
    if (age >= 25) return {status: 'skip', reason: 'katalóg líg sa nenačítal', t};
  }
}

// Záložky trhov nad zoznamom (len prepnutie zobrazenia; nikdy kurz ani tiket).
const LIST_TABS = {totals: 'celkový počet gólov|góly - nad\\/pod|total goals|goals over\\/under', btts: 'obidva tímy skórujú|both teams to score', dc: 'dvojitá šanca|double chance',
  // hokej: výsledok v riadnom čase 1/X/2 (záložka na stránke súťaže). Bet365 posiela popisy záložiek v rôznych jazykoch
  // (naživo 11. 11.: NHL „3 možnosti“, česká Extraliga „3 esélyes“) -> berie sa záložka začínajúca „3 “ / „3-“; či je to
  // naozaj riadny čas, potvrdí až adresa po prepnutí (…/E170008/F20/), inak sa nič nečíta.
  regtime: '3 možnosti|3-way|3[ -]\\S{3,14}'};
// Zoznam: 1/X/2 po načítaní stránky, potom ďalšie trhy klikom na záložku trhu. Každý trh sa odošle zvlášť (má vlastnú adresu).
async function visitList(job, d, url, entered) {
  const t = {}, markets = ['h2h', ...(job.markets || []).filter(m => LIST_TABS[m])], counts = {};
  let prev = [], mi = 0, rows = -1, rowsAt = 0, last = null, lastHref = url, stageAt = entered, en, lastMem = null, memAt = 0;
  // Nezávislý režim: po prečítaní 1/X/2 dostane plánovač riadky aj zápasy z pamäte stránky (čísla zápasov, začiatky).
  const tell = list => { if (d.onList) { try { d.onList(job.target, list, lastMem); } catch (_) {} } };
  const flush = async now => { if (last) { await d.upload({url: lastHref, captured_at: now, data: d.merge ? d.merge(job, markets[mi], last, now) : last}); counts[markets[mi]] = last.rows.length; if (!mi) tell(last); } };
  // Pamäť stránky hovorí, ku ktorému zoznamu riadky patria; keď jasne menuje iný zoznam, riadky sa nečítajú.
  const lines = job.target[0] === 'H' || job.target[0] === 'V';
  const tag = lines ? 'C' + job.target.slice(1) : job.target[0] === 'T' ? 'E' + job.target.slice(1) : job.target;
  const memOk = m => { const ids = m && typeof m.key === 'string' ? (m.key.match(lines ? /#C\d+(?=#)/g : /#[JE]\d+(?=#)/g) || []).map(x => x.slice(1)) : []; return !ids.length || ids.includes(tag); };
  let tabTries = 0, dead = false, unAt = 0;
  let lim = 5;       // koľko sekúnd čakať na ďalší trh (po priamom načítaní adresy dlhšie ako po prepnutí záložky)
  const advance = async now => {       // ďalší trh, ktorého záložka na stránke je; null = hotovo
    for (mi++; mi < markets.length && !dead; mi++) {
      // Pred ďalším prepnutím trhu (navigate aj klik) znova zákaz: tesne predtým mohol bežať `await flush(…)`.
      if (deniedNow(d)) return {status: 'denied'};
      // Hokej, riadny čas: popisy záložiek chodia v rôznych jazykoch („3 možnosti“, „3-Way“, „3 esélyes“ – naživo 11. 11.),
      // adresa je však vždy rovnaká -> stránka sa otvorí priamo adresou, žiadne hľadanie podľa textu.
      if (markets[mi] === 'regtime' && job.target[0] === 'H' && typeof d.tab.navigate === 'function') {
        try { if (await d.tab.navigate(ORIGIN + '/AC/B17/C' + job.target.slice(1) + '/D48/E170008/F20/', () => deniedNow(d)) === false) return {status: 'denied'}; }
        catch (_) { if (d.tab.closed) return {status: 'closed'}; continue; }
        rows = -1; last = null; stageAt = d.now(); lim = 12; return null;
      }
      lim = 5;
      let c = 'none'; try { c = await d.tab.evaluate(tabExpression(LIST_TABS[markets[mi]], 0)); } catch (_) { if (d.tab.closed) return {status: 'closed'}; }
      if (c === 'clicked') { rows = -1; last = null; stageAt = d.now(); tabTries = 0; return null; }
    }
    return {status: 'done', rows: counts.h2h || 0, extra: counts, en, t: {...t, lists: +(d.now() - entered).toFixed(2)}};
  };
  for (;;) {
    if (deniedNow(d)) return {status: 'denied'};
    await d.sleep(mi ? 250 : 500);
    if (deniedNow(d)) return {status: 'denied'};       // zákaz počas čakania: stránka sa už nečíta (ani sa nekliká na trh)
    const now = d.now(), age = now - entered, sAge = now - stageAt, market = markets[mi];
    let r;
    try { r = JSON.parse(await d.tab.evaluate(readExpression(d.domSrc, {now, prev, mem: !!d.onList && !mi}))); }
    catch (e) {
      if (d.tab.closed) return {status: 'closed'};
      if (!mi && age >= 20) return {status: 'fail', reason: 'stránka neodpovedá'};
      if (mi && sAge >= lim) { const fin = await advance(now); if (fin) return fin; }
      continue;
    }
    if (r.blocked) return {status: 'blocked'};
    if (!(listKey(r.href) === job.target && listMarketOf(r.href) === market)) {      // stránka (ešte) neukazuje náš zoznam / trh – nič nečítať
      if (!mi && age >= 10) {
        let seen = ''; try { seen = decodeURIComponent(new URL(r.href).hash).slice(0, 80); } catch (_) {}
        return {status: 'fail', reason: 'karta ukazuje inú adresu (' + seen + ' namiesto ' + job.target + ')'};
      }
      // Záložka sa neprepla (naživo 12. 11.: pri pomalšom načítaní stránka na prvé kliknutie ešte nereaguje a zberač potom hodinu
      // nečítal góly, oba dajú gól ani dvojitú šancu) -> po 1,5 s kliknúť znova, najviac dvakrát.
      if (mi && lim === 5 && sAge >= 1.5 && tabTries < 1) { if (deniedNow(d)) return {status: 'denied'}; tabTries++; try { await d.tab.evaluate(tabExpression(LIST_TABS[market], 0)); } catch (_) {} stageAt = d.now(); continue; }
      // Ani druhé kliknutie záložku neprepne = záložky na tejto stránke teraz nereagujú (oklieštený obsah): ďalšie trhy tejto
      // návštevy už neskúšať (každý by stál ďalších 6 s).
      if (mi && sAge >= Math.min(lim, 3)) { if (lim === 5) dead = true; const fin = await advance(now); if (fin) return fin; }
      continue;
    }
    if (t.route == null) t.route = +age.toFixed(2);
    prev = r.prev || []; lastHref = r.href; en = r.en;
    if (d.note && !mi) d.note(r);
    const mine = !r.mem || memOk(r.mem);
    if (!mi && r.mem && mine && r.mem.rows.length) { if (!lastMem) memAt = now; lastMem = r.mem; }
    const n = mine && r.list && r.list.list === job.target && (r.list.market || 'h2h') === market ? r.list.rows.length : 0;
    if (n > 0) {
      last = r.list;
      if (n !== rows) { rows = n; rowsAt = now; }
      // Hotové, keď má stránka riadky a ich počet sa chvíľu nemení (zoznam sa dokreslil).
      if (sAge >= (mi ? (lim > 5 ? 2.5 : 0.8) : 2.5) && now - rowsAt >= (mi ? (lim > 5 ? 1.2 : 0.8) : 1.5)) { await flush(now); const fin = await advance(now); if (fin) return fin; continue; }
    }
    // Stránka je načítaná (zápasy v pamäti stránky sú), ale čitateľný riadok žiadny – typicky liga, kde sa práve hrá len naživo:
    // nečakať 30 s (naživo 11. 11.: Slovensko - Pohár počas zápasu). Plánovač dostane aspoň zápasy z pamäte.
    if (!mi && !last && lastMem && now - memAt >= 4 && age >= 8) { tell(null); return {status: 'skip', reason: 'v zozname nie sú čitateľné riadky (zápasy naživo?)', t}; }
    // „Nie je dostupný“ musí vydržať aspoň 3 s a stránka byť aspoň 7 s stará: hláška sa pri pomalom načítaní ukáže aj na chvíľu
    // pred obsahom (naživo 12. 11.: Challenger Orleans a Monastir s 5 a 6 zápasmi boli takto označené ako prázdne).
    if (r.unavailable) { if (!unAt) unAt = now; } else unAt = 0;
    if (!mi && ((unAt && now - unAt >= 3 && age >= 7) || age >= 30)) {
      if (last) { await flush(now); const fin = await advance(now); if (fin) return fin; continue; }
      if (!r.unavailable && lastMem) tell(null);       // riadky sa z textu neprečítali, ale zápasy z pamäte stránky poznáme (detaily pôjdu)
      return {status: 'skip', reason: r.unavailable ? 'zoznam nie je dostupný' : 'zoznam sa nenačítal', t};
    }
    // Trh, ktorý Bet365 pre tento zoznam neponúka („Tento obsah sa nedá zobraziť“ – bežné pri vzdialených zápasoch): hneď ďalej.
    if (mi && ((r.nocontent && sAge >= 0.8) || (r.unavailable && sAge >= 4) || sAge >= lim)) { await flush(now); const fin = await advance(now); if (fin) return fin; }
  }
}

const SETTLE_SEC = 1.2;
async function visitLoop(job, d, url, isList, entered) {
  const t = {};
  const id = isList ? '' : job.target.event_id;
  const wantMain = !isList && job.phase === 'main';
  const wantAsian = !isList && football(job.target) && job.target.markets.some(k => k.startsWith('ah_')) && !(d.asianOff && d.asianOff(job.target));
  let prev = [], last = '', asked = false, askedAt = 0, matchedAt = 0, readyAt = 0, rows = -1, rowsAt = 0, lastList = null, lastHref = url;
  let stage = 'main', tabAt = 0, tabTry = 0, ahAt = 0, expanded = false, expandedAt = 0, cellsAt = 0;
  const fin = extra => ({status: 'done', t, ...extra});
  // Alternatívne čiary AH sa na Bet365 otvoria len niekedy (11. 11. 2026 naživo: 2 min áno na všetkých kartách, potom dlho nie,
  // bez zmeny u nás). `altStat` je spoločný pre všetky karty: po 8 neúspechoch za sebou sa Enter skúša len pri každej 15. návšteve
  // (bez čakania navyše); prvý úspech (2+ čiary) ho hneď zapne naplno.
  const S = d.altStat;
  const altOn = d.altAh !== false && (!S || S.fails < 8 || (S.probe = (S.probe || 0) + 1) % 15 === 0);
  const altDone = n => { if (S && asked) { if (n >= 2) S.fails = 0; else S.fails++; } };
  for (;;) {
    if (deniedNow(d)) return {status: 'denied'};      // zákaz prišiel počas návštevy: nič ďalšie neklikať
    await d.sleep(stage === 'asian' ? 250 : 500);
    if (deniedNow(d)) return {status: 'denied'};       // zákaz počas čakania: nič nečítať (evaluate vie klikať a rozbaliť trh)
    const now = d.now(), age = now - entered;
    if (job.kind === 'detail' && d.preempt && d.preempt()) return {status: 'preempted'};
    // 11. 11. 2026 (Windows, naživo): po kliknutí automatu na nadpis „Alternatívne stávky - Ázijský hendikep“ Bet365 trh
    // nevykreslil (0 cien; skúšané: klik skriptom aj myšou, 3 kliky, šípka, karta bez zmenenej veľkosti), človeku sa otvoril.
    // `alt_ah: false` v config.json klik vypne (žiadne zbytočné požiadavky) a číta sa len hlavná čiara.
    const altAh = altOn;
    const clickAsian = altAh && stage === 'asian' && !asked;
    let r;
    try { r = JSON.parse(await d.tab.evaluate(readExpression(d.domSrc, {now, prev, clickAsian, keyAsian: clickAsian && !!d.tab.key, diag: stage === 'main' && wantAsian, heads: stage === 'asian',
      // Rozbalenie zavretého trhu až 0,6 s po prvom zobrazení cien: hneď pri prvom vykreslení sa stránka ešte prekresľuje (príde živý
      // kurz) a Enter sa stratil – naživo 12. 11.: Enter odišiel pri všetkých detailoch, dvojitá šanca sa neotvorila ani raz.
      expand: stage === 'main' && !isList && !expanded && readyAt && now - readyAt >= 0.6 ? (d.expand || []) : [], expandKey: !!d.tab.key}))); }
    catch (e) {
      if (d.tab.closed) return {status: 'closed'};
      if (age >= 20) return {status: 'fail', reason: 'stránka neodpovedá'};
      continue;       // počas načítavania stránky čítanie občas zlyhá
    }
    if (r.blocked) return {status: 'blocked'};
    if (deniedNow(d)) return {status: 'denied'};       // zákaz počas čítania: ďalej nič neklikať ani nerozbaľovať
    const onRoute = matchesRoute(r.href, url) || (tabAt > 0 && sameEvent(r.href, id));
    if (!onRoute) {      // stránka (ešte) nie je na našej adrese – nič z nej nečítať
      if (age >= 10) {      // do správy aj skutočná adresa (len časť za #), aby sa dalo zistiť, v čom sa líši od očakávanej
        let seen = ''; try { seen = decodeURIComponent(new URL(r.href).hash).slice(0, 80); } catch (_) {}
        return {status: 'fail', reason: 'karta ukazuje inú adresu (' + seen + ' namiesto ' + (isList ? job.target : url.split('#')[1]) + ')'};
      }
      continue;
    }
    if (t.route == null) t.route = +age.toFixed(2);
    prev = r.prev || []; lastHref = r.href;
    if (r.expandFocus && !expanded && d.tab.key) { expanded = true; expandedAt = now; t.exp = +age.toFixed(2); try { await d.tab.key('Enter'); } catch (_) {} }
    else if (r.expandAt && !expanded && d.tab.click) { expanded = true; expandedAt = now; try { await d.tab.click(r.expandAt[0], r.expandAt[1]); } catch (_) {} }
    if (stage === 'asian' && (r.unavailable || (r.nocontent && now - tabAt >= 1) || now - tabAt >= (altAh ? 6 : 3))) { altDone(0); return fin({noAsian: !ahAt, href: r.href, nocontent: r.nocontent, heads: r.heads, keys: ((r.data || {}).markets || []).map(m => m.key), un: r.unavailable}); }
    if (r.unavailable && age >= 2.5) {      // Bet365 zápas neponúka -> server tip s týmto zápasom nepošle
      // V oklieštenom režime to neplatí (ten istý zápas je o pár minút dostupný): serveru nič nehlásiť, skúsiť čoskoro znova.
      if (d.degraded && d.degraded()) return {status: 'skip', soft: true, reason: 'zápas nedostupný v oklieštenom obsahu Bet365', t};
      await d.upload({url: lastHref, captured_at: now, data: {schema: 'bet365-unavailable-v1', event_id: id}});
      return {status: 'skip', gone: true, reason: 'stránka zápasu nie je k dispozícii', t};
    }
    const data = r.data;
    if (d.note && data && data.event_id === id && stage === 'main') d.note(r);
    if (data && data.event_id === id) {
      if (r.clicked) { asked = true; askedAt = now; }      // až keď sa nadpis alternatívnych čiar naozaj rozbalil (hneď po prepnutí záložky ešte nie je)
      // Nadpis má zameranie -> jeden Enter (len rozbalenie trhu; nikdy kurz, tiket ani účet).
      if (r.altFocus && !asked && d.tab.key && !deniedNow(d)) { asked = true; askedAt = now; t.alt = +age.toFixed(2); try { await d.tab.key('Enter'); } catch (_) {} }
      if (!matchedAt) { matchedAt = now; t.data = +age.toFixed(2); }
      const sig = JSON.stringify(data), mk = data.markets || [];
      // Odoslať hneď, ako sú ceny na stránke (overenie tipu nečaká); pri zmene ceny počas návštevy znova.
      // t.ups = koľkokrát sa počas návštevy odoslali ceny (2+ = živá hodnota prepísala prvý, uložený obraz) – vidno vo visits.log
      // t.k = ktoré druhy trhov odišli (h2h, totals, ah, btts, dnb, dc) – vidno vo visits.log
      if (mk.length && sig !== last) { await d.upload({url: lastHref, captured_at: now, data}); last = sig; t.ups = (t.ups || 0) + 1; t.k = [...new Set([...(t.k ? t.k.split(',') : []), ...mk.map(m => m.key.split('_')[0])])].join(','); }
      if (stage === 'asian') {
        if (!ahAt && mk.some(m => m.key.startsWith('ah_')) && sameEvent(r.href, id) && !matchesRoute(r.href, url)) { ahAt = now; t.ah = +age.toFixed(2); }
        // Bez klikania na alternatívne čiary netreba čakať celé 3 s: hlavný trh je vykreslený a 0,6 s nedal čiaru na .5
        // (celá/štvrťová čiara) -> hotovo. Naživo 11. 11.: 29 zo 41 návštev záložky takto čakalo zbytočne.
        // To isté platí, keď zápas alternatívne čiary vôbec nemá (nadpis „Alternatívne stávky - Ázijský hendikep“ na záložke chýba).
        const hasAlt = (r.heads || []).some(h => h === 'Alternatívne stávky - Ázijský hendikep' || h === 'Alternative Asian Handicap');
        if ((!altAh || !hasAlt) && !asked && !ahAt && r.ahCells > 0 && sameEvent(r.href, id) && !matchesRoute(r.href, url)) {
          if (!cellsAt) cellsAt = now;
          else if (now - cellsAt >= 0.6) return fin({noAsian: true, early: true, href: r.href, heads: r.heads, keys: mk.map(m => m.key)});
        }
        // 1 s od prvej čiary; po Enter-i na alternatívne čiary ešte aspoň 1,5 s na ich načítanie (inak by odišla len hlavná čiara)
        if (ahAt && now - ahAt >= 1 && (!askedAt || now - askedAt >= 1.5)) { const nah = mk.filter(m => m.key.startsWith('ah_')).length; altDone(nah); return fin({n: mk.length, ah: nah}); }
        // Záložka sa neprepla (kliknutý bol neaktívny prvok): skúsiť ďalšieho kandidáta, najviac 3.
        if (!ahAt && matchesRoute(r.href, url) && now - tabAt >= 1.2 && tabTry < 3) {
          if (deniedNow(d)) return {status: 'denied'};       // po `await d.upload` vyššie
          let c = 'none'; try { c = await d.tab.evaluate(asianTabExpression(++tabTry)); } catch (_) {}
          if (c !== 'clicked') return fin({noAsian: true}); tabAt = now;
        }
        continue;
      }
      if (!readyAt && (!wantMain || mk.some(m => m.key === 'h2h'))) { readyAt = now; t.ready = +age.toFixed(2); }
      // 11. 11. 2026 (naživo): stránka najprv vykreslí uložený (starší) kurz a živú hodnotu doplní o 0,2–0,5 s neskôr
      // (2 z 9 zápasov: 1X2 2.70 -> 2.50, 3.20 -> 3.70). Po prvom zobrazení preto ešte SETTLE_SEC počkať – zmenená cena
      // sa odošle znova (vyššie), takže server dostane živú hodnotu, nie prvý obraz.
      // po rozbalení zavretého trhu (dvojitá šanca) ešte 0,8 s na vykreslenie jeho cien
      if (readyAt && age >= (wantAsian ? 1.5 : 2.5) && now - readyAt >= SETTLE_SEC && (!expandedAt || now - expandedAt >= 0.8 || mk.some(m => m.key === 'dc'))) {
        if (!wantAsian) return fin({n: mk.length, en: r.en});
        if (d.dump) { try { await d.dump(id + '-main'); } catch (_) {} }
        if (deniedNow(d)) return {status: 'denied'};       // po `await d.upload`/`dump` vyššie
        let c = 'none'; try { c = await d.tab.evaluate(asianTabExpression(0)); } catch (_) {}
        if (c !== 'clicked') return fin({n: mk.length, noAsian: true, diag: r.diag});
        stage = 'asian'; tabAt = now; t.tab = +age.toFixed(2); continue;
      }
      // Správny zápas, ale hľadaný trh na stránke nie je: nečakať 20 s.
      if (now - matchedAt >= 6) return fin({empty: true});
    }
    if (!r.visible && !data && age >= 10) return {status: 'skip', reason: 'okno je skryté a stránka sa nevykreslila'};
    if (age >= 20) return matchedAt ? fin({empty: true}) : {status: 'fail', reason: 'detail sa nenačítal do 20 s'};
  }
}

// Slučka jednej karty. d: {name, planner, plan(), tab, domSrc(), now, sleep, upload, stats, minGap, stopped(), stopAll(reason)}.
export async function runLane(d) {
  const st = d.stats;
  let fails = 0, pauses = 0, lastNav = 0, visits = 0, born = d.now();
  // Pamäť: Chrome nepoužívanú pamäť stránok sám neupratuje (okno narástlo na ~1,6 GB za 40 min). Po každých `gcEvery`
  // návštevách upratanie; raz za `recycleSec` výmena karty za novú (nový proces = všetko uvoľnené). Nie počas čakajúceho overenia.
  const tidy = async () => {
    visits++;
    if (d.recycle && d.recycleSec > 0 && d.now() - born >= d.recycleSec && !d.planner.pendingVerify()) {
      try { const nt = await d.recycle(); if (nt) { d.tab = nt; born = d.now(); visits = 0; return; } } catch (_) {}
      born = d.now() - d.recycleSec + 300;       // nepodarilo sa: skúsiť znova o 5 min, nie po každej návšteve
    }
    if (d.gcEvery > 0 && visits % d.gcEvery === 0 && d.tab.gc) { try { await d.tab.gc(); } catch (_) {} }
  };
  // Stránka (zoznam, katalóg líg) má cieľ ako text („J1“, „E123“, „catalog“), zápas ako objekt s číslom zápasu.
  const page = job => typeof job.target === 'string';
  const set = (reason, job) => { st.lanes[d.name] = {reason, target: job ? (page(job) ? {event_id: job.target, home: (job.kind === 'catalog' ? 'Katalóg líg' : 'Zoznam ' + job.target), away: ''}
    : {event_id: job.target.event_id, home: job.target.home || '', away: job.target.away || ''}) : null, phase: job?.phase || ''}; };
  const P0 = d.planner;
  while (!d.stopped()) {
    if (d.tab.closed) return 'closed';
    if (d.paused && d.paused()) { set('Pozastavené – prihlás sa na Bet365 v tomto okne'); await d.sleep(1000); continue; }
    // Nezávislý režim plán servera nepotrebuje (zo servera berie len overenia tipov, keď je plán čerstvý).
    if (!d.standalone && !freshPlan(d.plan(), d.now())) { set('Čakám na čerstvý plán servera'); await d.sleep(1000); continue; }
    const job = d.planner.next(d.name);
    if (!job) { set('Čakám na ďalšie kolo'); await d.sleep(500); continue; }
    // Pokojné tempo: medzi dvoma otvoreniami stránky v jednej karte najmenej minGap s (overenie tipu nečaká).
    const wait = job.kind === 'verify' ? 0 : lastNav + d.minGap - d.now();
    if (wait > 0) await d.sleep(wait * 1000);
    let res; const cur = job;
    set('Načítavam ' + (cur.kind === 'list' ? 'zoznam' : cur.kind === 'catalog' ? 'katalóg líg' : cur.kind === 'verify' ? 'overenie tipu' : 'detail'), cur);
    lastNav = d.now();
    try {
      res = await visit(cur, {tab: d.tab, domSrc: d.domSrc(), now: d.now, sleep: d.sleep, upload: d.upload, period: d.planner.period(),
        expand: d.expand, preempt: () => !!d.planner.pendingVerify(), denied: d.denied, shot: d.shot && (n => d.shot(d.tab, n)), dump: d.dump && d.dump() ? (n => d.dumpWrite(d.tab, n)) : null, dumpDone: d.dumpDone, asianOff: t => d.planner.asianOff(t), altAh: d.altAh, altStat: d.altStat,
        onList: P0.observeList ? (id, list, mem) => P0.observeList(id, list, mem) : null, onCatalog: P0.setCatalog ? (rows, sport) => P0.setCatalog(rows, sport) : null,
        merge: P0.mergeList ? (j, market, list, at) => P0.mergeList(j, market, list, at) : null,
        note: P0.note ? r => P0.note(r) : null, degraded: P0.degraded ? () => P0.degraded() : null});
    } catch (e) { res = {status: d.tab.closed ? 'closed' : 'fail', reason: 'chyba karty'}; }
    const deg = !!(P0.degraded && P0.degraded());
    if (deg && res && typeof res === 'object') res.deg = true;       // do záznamu: návšteva prebehla v oklieštenom režime
    if (!page(job)) {
      const P = d.planner, id = job.target.event_id;
      if (res.gone) P.miss(P.gone, id);
      else if (res.soft) P.defer(id, 300);
      // „bez ázijských stávok“ sa zapamätá len z plného obsahu (v oklieštenom ázijské stávky chýbajú pri všetkých zápasoch)
      else if (res.status === 'done') { P.found(P.gone, id); if (res.noAsian) { if (!deg) P.miss(P.noAsian, id); } else if (res.t && res.t.ah != null) P.found(P.noAsian, id); }
    }
    d.planner.finish(job, res.status, res);
    try { d.log && d.log({lane: d.name, kind: job.kind, id: page(job) ? job.target : job.target.event_id, sport: job.target.sport,
      home: job.target.home, start: job.target.start, phase: cur.phase, ...res}); } catch (_) {}
    // Zákaz z plánu brány alebo miestny zákaz nie je blokácia stránky: bráne sa nehlási (inak by si automat
    // sám natrvalo zakázal Bet365) a po povolení sa pokračuje bez zásahu človeka.
    if (res.status === 'denied') return 'stopped';
    if (res.status === 'blocked') { d.stopAll('Stránka žiada overenie alebo blokuje prístup; skontroluj okno Bet365'); return 'blocked'; }
    if (res.status === 'closed') return 'closed';
    if (res.status === 'preempted') continue;
    await tidy();
    if (res.status === 'done') {
      fails = 0; pauses = 0; st.done++; st.last_page_at = d.now();
      if (job.kind === 'list') st.lists_done++; else if (job.kind === 'verify') st.verifies++;
      continue;
    }
    st.skipped++; st.lastSkip = (res.reason || '') + (page(job) ? ' (' + job.target + ')' : ' (' + (job.target.home || job.target.event_id) + ')');
    if (res.status === 'skip') { fails = 0; continue; }
    // Stránka sa nenačítala: 3× po sebe -> pauza 5 min; ani po 6 pauzách -> koniec tejto karty (žiadne nekonečné skúšanie).
    if (++fails >= 3) {
      fails = 0;
      if (++pauses > 6) { set('Stránky sa nenačítavajú ani po 6 pokusoch – skontroluj okno Bet365'); return 'failed'; }
      set(res.reason + '; skúsim znova o 5 min (pokus ' + pauses + '/6)');
      const until = d.now() + 300;
      while (!d.stopped() && d.now() < until && !d.tab.closed) await d.sleep(1000);
    }
  }
  return 'stopped';
}
