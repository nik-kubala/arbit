// Logika samostatného Bet365 automatu (bez siete a bez Chrome – dá sa testovať samostatne).
// Zásady ako pri rozšírení: len čítanie otvorenej stránky, žiadne kliknutie na kurz/tiket/účet, pri blokácii
// alebo výzve na overenie okamžitý STOP (neobchádzať), adresy sa skladajú iba z čísel z plánu servera.
const HOSTS = ['www.365365104.com', '365365104.com', 'www.bet365.com', 'bet365.com'];
const ORIGIN = 'https://www.365365104.com/#';
const digits = v => typeof v === 'string' && /^\d{1,12}$/.test(v);

export const freshPlan = (p, now) => p?.bet365?.enabled === true && p.bet365.version === 2 && Number.isFinite(p.at)
  && p.at > 0 && now - p.at <= 60 && p.at <= now + 2;
export const safeTarget = t => !!t && digits(t.event_id) && Number.isFinite(t.start) && Array.isArray(t.markets)
  && t.markets.every(k => typeof k === 'string');
export const listOk = id => typeof id === 'string' && /^[JET]\d{1,12}$/.test(id);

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
export function listKey(url, wantMarket) {
  let u, h;
  try { u = new URL(url); h = decodeURIComponent(u.hash.slice(1)); } catch (_) { return null; }
  if (u.protocol !== 'https:' || !HOSTS.includes(u.hostname)) return null;
  let m = /^\/AC\/B1\/C1\/D1002\/G(\d{1,6})\/J(\d{1,4})\/(?:I\d{1,3}\/)?Q1\/F\^(\d{1,5})\/$/.exec(h);
  if (m) return G_MARKET[m[1]] ? (wantMarket ? G_MARKET[m[1]] : 'J' + m[2]) : null;
  m = /^\/AC\/B13\/C1\/D1002\/E(\d{1,12})\/F1\/G83\/$/.exec(h);
  if (m) return wantMarket ? 'h2h' : 'T' + m[1];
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
;const R = module.exports, o = ${JSON.stringify({now: o.now, prev: o.prev || [], clickAsian: !!o.clickAsian, keyAsian: !!o.keyAsian, diag: !!o.diag, heads: !!o.heads, expand: o.expand || []})};
const prev = new Map(o.prev), href = location.href, main = document.querySelector('[role="main"]');
const text = main ? (main.textContent || '') : '', body = document.body ? (document.body.textContent || '') : '';
const out = {href, visible: document.visibilityState !== 'hidden', en: /Full Time Result|Asian Lines|Top Leagues|Both Teams to Score/.test(text), nocontent: /obsah sa nedá zobraziť|content (?:is not|cannot be) (?:available|displayed)/i.test(text)};
if (R.listId(href)) {
  const list = R.readList(document, href, o.now, prev), n = list ? list.rows.length : 0;
  out.list = list; out.blocked = !n && R.blockedPage(text || body); out.unavailable = !n && R.unavailablePage(text);
} else {
  const data = R.read(document, href, o.now, prev) || R.readTennis(document, href, o.now, prev);
  out.data = data; out.blocked = !data && R.blockedPage(text || body); out.unavailable = !data && R.unavailablePage(text);
  if (data && o.expand && o.expand.length) {      // zavretý trh (napr. Dvojitá šanca): kliknutie len na NADPIS trhu
    for (const card of document.querySelectorAll('[role="main"] .rrb-48')) {
      const heading = card.querySelector('.rrb-e638');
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
  }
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
  key(job) { return job.kind === 'list' ? job.target : job.target.event_id; }
  take(job) { this.inflight.add(this.key(job)); return job; }
  finish(job, status) {
    this.inflight.delete(this.key(job));
    if (status === 'preempted' || status === 'closed') { if (job.kind === 'verify') this.verifyTried.delete(job.target.event_id); return; }
    this.count++;
    // Zoznam, ktorý Bet365 neukázal (skončený turnaj, prázdna oblasť), skúsiť znova až o 10 min – nie každé kolo.
    if (job.kind === 'list') this.listVisited.set(this.key(job), this.now() + (status === 'skip' || status === 'fail' ? Math.max(0, 600 - this.listSec()) : 0)); else this.visited.set(job.target.event_id, this.now());
    for (const m of [this.visited, this.verifyTried, this.gone, this.noAsian]) while (m.size > 3000) m.delete(m.keys().next().value);
  }
}

// Jedna návšteva stránky. d: {tab, domSrc, now(), sleep(ms), upload(item), period, preempt?()}.
// Vráti {status: 'done'|'skip'|'fail'|'blocked'|'preempted'|'closed', reason?, rows?}.
export async function visit(job, d) {
  const isList = job.kind === 'list';
  const url = isList ? listRoute(job.target, d.period) : detailRoute(job.target, 'main');
  try { await d.tab.navigate(url); }
  catch (e) { return {status: d.tab.closed ? 'closed' : 'fail', reason: 'stránka sa neotvorila'}; }
  const entered = d.now();
  const res = isList ? await visitList(job, d, url, entered) : await visitLoop(job, d, url, isList, entered);
  if (d.dump && res.status === 'done' && res.t && res.t.ah != null) {       // dočasná diagnostika: HTML záložiek na doplnenie čítačky
    try {
      await d.dump(job.target.event_id + '-asian');
      for (const [nm, re] of [['goals', 'góly|goals'], ['result', 'výsledok|result'], ['half', '1\\.\\/2\\. polčas|half']]) {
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

// Záložky trhov nad zoznamom (len prepnutie zobrazenia; nikdy kurz ani tiket).
const LIST_TABS = {totals: 'celkový počet gólov|góly - nad\\/pod|total goals|goals over\\/under', btts: 'obidva tímy skórujú|both teams to score', dc: 'dvojitá šanca|double chance'};
// Zoznam: 1/X/2 po načítaní stránky, potom ďalšie trhy klikom na záložku trhu. Každý trh sa odošle zvlášť (má vlastnú adresu).
async function visitList(job, d, url, entered) {
  const t = {}, markets = ['h2h', ...(job.markets || []).filter(m => LIST_TABS[m])], counts = {};
  let prev = [], mi = 0, rows = -1, rowsAt = 0, last = null, lastHref = url, stageAt = entered, en;
  const flush = async now => { if (last) { await d.upload({url: lastHref, captured_at: now, data: last}); counts[markets[mi]] = last.rows.length; } };
  const advance = async now => {       // ďalší trh, ktorého záložka na stránke je; null = hotovo
    for (mi++; mi < markets.length; mi++) {
      let c = 'none'; try { c = await d.tab.evaluate(tabExpression(LIST_TABS[markets[mi]], 0)); } catch (_) { if (d.tab.closed) return {status: 'closed'}; }
      if (c === 'clicked') { rows = -1; last = null; stageAt = d.now(); return null; }
    }
    return {status: 'done', rows: counts.h2h || 0, extra: counts, en, t: {...t, lists: +(d.now() - entered).toFixed(2)}};
  };
  for (;;) {
    await d.sleep(mi ? 250 : 500);
    const now = d.now(), age = now - entered, sAge = now - stageAt, market = markets[mi];
    let r;
    try { r = JSON.parse(await d.tab.evaluate(readExpression(d.domSrc, {now, prev}))); }
    catch (e) {
      if (d.tab.closed) return {status: 'closed'};
      if (!mi && age >= 20) return {status: 'fail', reason: 'stránka neodpovedá'};
      if (mi && sAge >= 5) { const fin = await advance(now); if (fin) return fin; }
      continue;
    }
    if (r.blocked) return {status: 'blocked'};
    if (!(listKey(r.href) === job.target && listMarketOf(r.href) === market)) {      // stránka (ešte) neukazuje náš zoznam / trh – nič nečítať
      if (!mi && age >= 10) {
        let seen = ''; try { seen = decodeURIComponent(new URL(r.href).hash).slice(0, 80); } catch (_) {}
        return {status: 'fail', reason: 'karta ukazuje inú adresu (' + seen + ' namiesto ' + job.target + ')'};
      }
      if (mi && sAge >= 5) { const fin = await advance(now); if (fin) return fin; }
      continue;
    }
    if (t.route == null) t.route = +age.toFixed(2);
    prev = r.prev || []; lastHref = r.href; en = r.en;
    const n = r.list && r.list.list === job.target && (r.list.market || 'h2h') === market ? r.list.rows.length : 0;
    if (n > 0) {
      last = r.list;
      if (n !== rows) { rows = n; rowsAt = now; }
      // Hotové, keď má stránka riadky a ich počet sa chvíľu nemení (zoznam sa dokreslil).
      if (sAge >= (mi ? 0.8 : 2.5) && now - rowsAt >= (mi ? 0.8 : 1.5)) { await flush(now); const fin = await advance(now); if (fin) return fin; continue; }
    }
    if (!mi && ((r.unavailable && age >= 4) || age >= 30)) {
      if (last) { await flush(now); const fin = await advance(now); if (fin) return fin; continue; }
      return {status: 'skip', reason: r.unavailable ? 'zoznam nie je dostupný' : 'zoznam sa nenačítal', t};
    }
    // Trh, ktorý Bet365 pre tento zoznam neponúka („Tento obsah sa nedá zobraziť“ – bežné pri vzdialených zápasoch): hneď ďalej.
    if (mi && ((r.nocontent && sAge >= 0.8) || sAge >= 5)) { await flush(now); const fin = await advance(now); if (fin) return fin; }
  }
}

const SETTLE_SEC = 1.2;
async function visitLoop(job, d, url, isList, entered) {
  const t = {};
  const id = isList ? '' : job.target.event_id;
  const wantMain = !isList && job.phase === 'main';
  const wantAsian = !isList && football(job.target) && job.target.markets.some(k => k.startsWith('ah_')) && !(d.asianOff && d.asianOff(job.target));
  let prev = [], last = '', asked = false, askedAt = 0, matchedAt = 0, readyAt = 0, rows = -1, rowsAt = 0, lastList = null, lastHref = url;
  let stage = 'main', tabAt = 0, tabTry = 0, ahAt = 0, expanded = false, cellsAt = 0;
  const fin = extra => ({status: 'done', t, ...extra});
  // Alternatívne čiary AH sa na Bet365 otvoria len niekedy (11. 11. 2026 naživo: 2 min áno na všetkých kartách, potom dlho nie,
  // bez zmeny u nás). `altStat` je spoločný pre všetky karty: po 8 neúspechoch za sebou sa Enter skúša len pri každej 15. návšteve
  // (bez čakania navyše); prvý úspech (2+ čiary) ho hneď zapne naplno.
  const S = d.altStat;
  const altOn = d.altAh !== false && (!S || S.fails < 8 || (S.probe = (S.probe || 0) + 1) % 15 === 0);
  const altDone = n => { if (S && asked) { if (n >= 2) S.fails = 0; else S.fails++; } };
  for (;;) {
    await d.sleep(stage === 'asian' ? 250 : 500);
    const now = d.now(), age = now - entered;
    if (job.kind === 'detail' && d.preempt && d.preempt()) return {status: 'preempted'};
    // 11. 11. 2026 (Windows, naživo): po kliknutí automatu na nadpis „Alternatívne stávky - Ázijský hendikep“ Bet365 trh
    // nevykreslil (0 cien; skúšané: klik skriptom aj myšou, 3 kliky, šípka, karta bez zmenenej veľkosti), človeku sa otvoril.
    // Neobchádzame to: `alt_ah: false` v config.json klik vypne (žiadne zbytočné požiadavky) a číta sa len hlavná čiara.
    const altAh = altOn;
    const clickAsian = altAh && stage === 'asian' && !asked;
    let r;
    try { r = JSON.parse(await d.tab.evaluate(readExpression(d.domSrc, {now, prev, clickAsian, keyAsian: clickAsian && !!d.tab.key, diag: stage === 'main' && wantAsian, heads: stage === 'asian',
      expand: stage === 'main' && !isList && !expanded ? (d.expand || []) : []}))); }
    catch (e) {
      if (d.tab.closed) return {status: 'closed'};
      if (age >= 20) return {status: 'fail', reason: 'stránka neodpovedá'};
      continue;       // počas načítavania stránky čítanie občas zlyhá
    }
    if (r.blocked) return {status: 'blocked'};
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
    if (r.expandAt && !expanded && d.tab.click) { expanded = true; try { await d.tab.click(r.expandAt[0], r.expandAt[1]); } catch (_) {} }
    if (stage === 'asian' && (r.unavailable || (r.nocontent && now - tabAt >= 1) || now - tabAt >= (altAh ? 6 : 3))) { altDone(0); return fin({noAsian: !ahAt, href: r.href, nocontent: r.nocontent, heads: r.heads, keys: ((r.data || {}).markets || []).map(m => m.key), un: r.unavailable}); }
    if (r.unavailable && age >= 2.5) {      // Bet365 zápas neponúka -> server tip s týmto zápasom nepošle
      await d.upload({url: lastHref, captured_at: now, data: {schema: 'bet365-unavailable-v1', event_id: id}});
      return {status: 'skip', gone: true, reason: 'stránka zápasu nie je k dispozícii', t};
    }
    const data = r.data;
    if (data && data.event_id === id) {
      if (r.clicked) { asked = true; askedAt = now; }      // až keď sa nadpis alternatívnych čiar naozaj rozbalil (hneď po prepnutí záložky ešte nie je)
      // Nadpis má zameranie -> jeden Enter (len rozbalenie trhu; nikdy kurz, tiket ani účet).
      if (r.altFocus && !asked && d.tab.key) { asked = true; askedAt = now; t.alt = +age.toFixed(2); try { await d.tab.key('Enter'); } catch (_) {} }
      if (!matchedAt) { matchedAt = now; t.data = +age.toFixed(2); }
      const sig = JSON.stringify(data), mk = data.markets || [];
      // Odoslať hneď, ako sú ceny na stránke (overenie tipu nečaká); pri zmene ceny počas návštevy znova.
      // t.ups = koľkokrát sa počas návštevy odoslali ceny (2+ = živá hodnota prepísala prvý, uložený obraz) – vidno vo visits.log
      if (mk.length && sig !== last) { await d.upload({url: lastHref, captured_at: now, data}); last = sig; t.ups = (t.ups || 0) + 1; }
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
          let c = 'none'; try { c = await d.tab.evaluate(asianTabExpression(++tabTry)); } catch (_) {}
          if (c !== 'clicked') return fin({noAsian: true}); tabAt = now;
        }
        continue;
      }
      if (!readyAt && (!wantMain || mk.some(m => m.key === 'h2h'))) { readyAt = now; t.ready = +age.toFixed(2); }
      // 11. 11. 2026 (naživo): stránka najprv vykreslí uložený (starší) kurz a živú hodnotu doplní o 0,2–0,5 s neskôr
      // (2 z 9 zápasov: 1X2 2.70 -> 2.50, 3.20 -> 3.70). Po prvom zobrazení preto ešte SETTLE_SEC počkať – zmenená cena
      // sa odošle znova (vyššie), takže server dostane živú hodnotu, nie prvý obraz.
      if (readyAt && age >= (wantAsian ? 1.5 : 2.5) && now - readyAt >= SETTLE_SEC) {
        if (!wantAsian) return fin({n: mk.length, en: r.en});
        if (d.dump) { try { await d.dump(id + '-main'); } catch (_) {} }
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
  const set = (reason, job) => { st.lanes[d.name] = {reason, target: job ? (job.kind === 'list' ? {event_id: job.target, home: 'Zoznam ' + job.target, away: ''}
    : {event_id: job.target.event_id, home: job.target.home || '', away: job.target.away || ''}) : null, phase: job?.phase || ''}; };
  while (!d.stopped()) {
    if (d.tab.closed) return 'closed';
    if (d.paused && d.paused()) { set('Pozastavené – prihlás sa na Bet365 v tomto okne'); await d.sleep(1000); continue; }
    if (!freshPlan(d.plan(), d.now())) { set('Čakám na čerstvý plán servera'); await d.sleep(1000); continue; }
    const job = d.planner.next(d.name);
    if (!job) { set('Čakám na ďalšie kolo'); await d.sleep(500); continue; }
    // Pokojné tempo: medzi dvoma otvoreniami stránky v jednej karte najmenej minGap s (overenie tipu nečaká).
    const wait = job.kind === 'verify' ? 0 : lastNav + d.minGap - d.now();
    if (wait > 0) await d.sleep(wait * 1000);
    let res; const cur = job;
    set('Načítavam ' + (cur.kind === 'list' ? 'zoznam' : cur.kind === 'verify' ? 'overenie tipu' : 'detail'), cur);
    lastNav = d.now();
    try {
      res = await visit(cur, {tab: d.tab, domSrc: d.domSrc(), now: d.now, sleep: d.sleep, upload: d.upload, period: d.planner.period(),
        preempt: () => !!d.planner.pendingVerify(), shot: d.shot && (n => d.shot(d.tab, n)), dump: d.dump && d.dump() ? (n => d.dumpWrite(d.tab, n)) : null, dumpDone: d.dumpDone, asianOff: t => d.planner.asianOff(t), altAh: d.altAh, altStat: d.altStat});
    } catch (e) { res = {status: d.tab.closed ? 'closed' : 'fail', reason: 'chyba karty'}; }
    if (job.kind !== 'list') {
      const P = d.planner, id = job.target.event_id;
      if (res.gone) P.miss(P.gone, id);
      else if (res.status === 'done') { P.found(P.gone, id); if (res.noAsian) P.miss(P.noAsian, id); else if (res.t && res.t.ah != null) P.found(P.noAsian, id); }
    }
    d.planner.finish(job, res.status);
    try { d.log && d.log({lane: d.name, kind: job.kind, id: job.kind === 'list' ? job.target : job.target.event_id, sport: job.target.sport,
      home: job.target.home, start: job.target.start, phase: cur.phase, ...res}); } catch (_) {}
    if (res.status === 'blocked') { d.stopAll('Stránka žiada overenie alebo blokuje prístup; skontroluj okno Bet365'); return 'blocked'; }
    if (res.status === 'closed') return 'closed';
    if (res.status === 'preempted') continue;
    await tidy();
    if (res.status === 'done') {
      fails = 0; pauses = 0; st.done++; st.last_page_at = d.now();
      if (job.kind === 'list') st.lists_done++; else if (job.kind === 'verify') st.verifies++;
      continue;
    }
    st.skipped++; st.lastSkip = (res.reason || '') + (job.kind === 'list' ? ' (' + job.target + ')' : ' (' + (job.target.home || job.target.event_id) + ')');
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
