// Samostatný Bet365 automat: ovláda DVE vlastné karty v Chrome, ktorý si používateľ spustil s ladiacim portom
// (bet365-automat.command). Číta plán zo servera (/api/ingest-wanted) a posiela prečítané kurzy na /api/ingest –
// rovnako ako rozšírenie, server sa nemení. Spustenie: node main.mjs
import fs from 'node:fs';
import path from 'node:path';
import zlib from 'node:zlib';
import {fileURLToPath} from 'node:url';
import {closeTab, listTabs, newWindowTab, Session, Tab, version} from './cdp.mjs';
import {Planner, StandalonePlanner, runLane} from './core.mjs';

const VERSION = 'cdp-1.0.0';
const HERE = path.dirname(fileURLToPath(import.meta.url));
const now = () => Date.now() / 1000;
const sleep = ms => new Promise(r => setTimeout(r, ms));
const say = (...a) => console.log(new Date().toLocaleTimeString('sk-SK'), ...a);

function loadConfig() {
  let c = {};
  try { c = JSON.parse(fs.readFileSync(path.join(HERE, 'config.json'), 'utf8')); } catch (_) {}
  const server = String(process.env.SUREBET_SERVER || c.server || '').replace(/\/$/, '');
  const token = String(process.env.SUREBET_TOKEN || c.token || '');
  if (!/^https?:\/\/[^\s]+$/.test(server) || !token) throw new Error('Chýba adresa servera alebo token (config.json). Spusti bet365-automat.command (Mac) alebo bet365-automat.cmd (Windows).');
  const port = Number(process.env.SUREBET_CDP_PORT || c.port) || 9222;
  return {server, token, base: 'http://127.0.0.1:' + port, minGap: Math.min(60, Math.max(3, Number(c.min_gap_sec) || 4)),
    tabs: Math.min(4, Math.max(2, Number(c.tabs) || 4)),       // počet kariet: 2–4 (viac = vyššie riziko obmedzenia zo strany Bet365)
    // Pamäť Chrome: upratanie po každých gc_every návštevách karty (0 = vypnuté), výmena karty za novú každých recycle_min minút (0 = vypnuté).
    // Naživo 11. 11.: okno rastie ~250 MB za minútu, upratanie trvá ~0,7 s -> po každých 5 návštevách (pri 20 okno stihlo narásť na 1,3 GB).
    gcEvery: c.gc_every === 0 ? 0 : Math.min(500, Math.max(1, Number(c.gc_every) || 5)),
    recycleMin: c.recycle_min === 0 ? 0 : Math.min(720, Math.max(10, Number(c.recycle_min) || 45)),
    altAh: c.alt_ah !== false,       // false = neklikať na nadpis alternatívneho ázijského handicapu (Windows 11. 11.: trh sa nevykreslil)
    // Nezávislý režim: plán si automat zostaví sám z katalógu líg na Bet365 (server netreba; berú sa z neho len overenia tipov).
    // detail_hours = detaily zápasov len do toľkých hodín pred začiatkom (1–168); skip = regióny/ligy mimo záujmu (regulárny výraz).
    standalone: c.standalone === true,
    detailHours: Math.min(168, Math.max(1, Number(c.detail_hours) || 48)),
    skip: typeof c.skip === 'string' && c.skip.trim() ? c.skip.trim() : 'esoccer|virtu',
    serverTargets: c.server_targets === true,       // true = v nezávislom režime čítať navyše aj zápasy a tenisové zoznamy, ktoré si žiada server
    // Športy nezávislého režimu: futbal (ligy, prehľady oblastí, detaily) a tenis (turnaje – víťaz zápasu). Napr. ["soccer"] = len futbal.
    // hockey / volleyball (11. 11. 2026): stránky súťaží – víťaz zápasu, pri hokeji aj góly nad/pod (vrátane predĺženia).
    sports: (s => s.length ? s : ['soccer', 'tennis', 'hockey', 'volleyball'])((Array.isArray(c.sports) ? c.sports : []).filter(s => ['soccer', 'tennis', 'hockey', 'volleyball'].includes(s))),
    // Zavreté trhy na detaile zápasu, ktoré sa majú rozbaliť kliknutím na NADPIS trhu (nikdy kurz): predvolene dvojitá šanca. [] = nič.
    expand: Array.isArray(c.expand) ? c.expand.filter(x => typeof x === 'string').slice(0, 6) : ['Dvojitá šanca', 'Double Chance']};
}
// Čítačka stránky je spoločná s rozšírením – jeden súbor, aby sa oprava prejavila na oboch miestach.
const DOM_PATHS = [path.join(HERE, 'bet365-dom.js'), path.join(HERE, '..', 'chrome-rozsirenie', 'bet365-dom.js'),
  path.join(HERE, '..', '..', 'extension', 'bet365-dom.js')];
let dom = {src: '', file: '', mtime: 0, checked: 0};
function domSrc() {
  if (dom.src && now() - dom.checked < 60) return dom.src;
  dom.checked = now();
  for (const f of DOM_PATHS) {
    try {
      const m = fs.statSync(f).mtimeMs;
      if (f !== dom.file || m !== dom.mtime) { dom = {src: fs.readFileSync(f, 'utf8'), file: f, mtime: m, checked: now()}; say('Čítačka stránky:', f); }
      return dom.src;
    } catch (_) {}
  }
  throw new Error('Nenašiel som bet365-dom.js (má byť v priečinku rozšírenia alebo pri tomto programe).');
}

const cfg = loadConfig();
let plan = {at: 0};
const altStat = {fails: 0};      // spoločná pamäť všetkých kariet: darí sa otvárať alternatívne čiary ázijského handicapu?
const stats = {done: 0, skipped: 0, verifies: 0, lists_done: 0, last_page_at: 0, lastSkip: '', lanes: {}, stop: '', connected: false};
const up = {queue: [], busy: false, last: 0, errors: 0, error: ''};

async function api(pathname, init = {}) {
  return fetch(cfg.server + pathname, {...init, headers: {'X-Ingest-Token': cfg.token, ...(init.headers || {})}, signal: AbortSignal.timeout(15000)});
}
async function flush() {
  if (up.busy || !up.queue.length) return;
  up.busy = true;
  const items = up.queue.splice(0, 30);
  try {
    const r = await api('/api/ingest', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Gzip': '1'},
      body: zlib.gzipSync(JSON.stringify({items}))});
    if (!r.ok && r.status !== 413) throw new Error('HTTP ' + r.status);
    up.last = now(); up.error = '';
  } catch (e) {
    up.errors++; up.error = /^HTTP [1-5]\d\d$/.test(e.message) ? e.message : 'network';
    up.queue = items.concat(up.queue).slice(-300);       // výpadok servera (napr. aktualizácia) – skúsiť znova
  } finally { up.busy = false; }
}
const LOG = path.join(HERE, 'visits.log');
function log(e) {
  try { if (fs.statSync(LOG).size > 3e6) fs.renameSync(LOG, LOG + '.1'); } catch (_) {}
  fs.appendFile(LOG, JSON.stringify({at: Math.round(now()), ...e}) + '\n', () => {});
}
// Pauza na prihlásenie: súbor pause.txt s obsahom „1“ (najviac 15 min od zápisu), „0“ = pokračovať.
function paused() {
  try { const f = path.join(HERE, 'pause.txt'); return fs.readFileSync(f, 'utf8').trim() === '1' && Date.now() - fs.statSync(f).mtimeMs < 15 * 60000; } catch (_) { return false; }
}
let dumps = 0;        // dočasná diagnostika: HTML prvých 2 zápasov po štarte (priečinok dumps/)
const dump = () => dumps > 0, dumpDone = () => { dumps--; };
async function dumpWrite(tab, name) {
  const html = await tab.evaluate(`(document.querySelector('[role="main"]') || {}).outerHTML || ''`);
  fs.mkdirSync(path.join(HERE, 'dumps'), {recursive: true});
  fs.writeFileSync(path.join(HERE, 'dumps', name + '.html'), String(html).slice(0, 1500000));
}
let shots = 0;
async function shot(tab, name) {      // dočasná diagnostika: obrázok stránky, ktorú Bet365 neukázal (najviac 12)
  if (shots >= 12) return; shots++;
  const r = await tab.s.send('Page.captureScreenshot', {format: 'jpeg', quality: 50}, 10000);
  fs.mkdirSync(path.join(HERE, 'shots'), {recursive: true});
  fs.writeFileSync(path.join(HERE, 'shots', name + '.jpg'), Buffer.from(r.data, 'base64'));
}
const upload = async item => { up.queue.push(item); await flush(); };

async function loadPlan() {
  try { const r = await api('/api/ingest-wanted?source=cdp'); if (r.ok) plan = await r.json(); } catch (_) {}
}
function runnerState(planner) {
  const lanes = Object.values(stats.lanes), busy = lanes.find(l => l.target) || lanes[0] || {};
  const active = stats.connected && !stats.stop;
  return {active, reason: stats.stop || (stats.connected ? (busy.reason || 'Pripravujem karty') : 'Chrome s ladiacim portom nebeží'),
    phase: busy.phase === 'asian' ? 'asian' : busy.phase === 'main' ? 'main' : '', done: stats.done, skipped: stats.skipped,
    total: planner.total(), tab_open: stats.connected, last_page_at: stats.last_page_at, target: busy.target || null};
}
async function heartbeat(planner) {
  try {
    await api('/api/extension-heartbeat', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({
      source: 'cdp', version: VERSION, collect: true, queue: up.queue.length, upload_last: up.last, upload_errors: up.errors,
      upload_error: up.error, runner: runnerState(planner)})});
  } catch (_) {}
}

// Vlastné karty: ich čísla si pamätáme v state.json, aby po reštarte programu nepribúdali nové. Cudzích kariet sa nedotýkame.
const STATE = process.env.SUREBET_STATE || path.join(HERE, 'state.json');
async function ownTab(name) {
  let st = {};
  try { st = JSON.parse(fs.readFileSync(STATE, 'utf8')); } catch (_) {}
  const tabs = await listTabs(cfg.base);
  let t = tabs.find(x => x.id === (st.tabs || {})[name]);
  if (!t) {
    t = await newWindowTab(cfg.base);
    st.tabs = {...(st.tabs || {}), [name]: t.id};
    fs.writeFileSync(STATE, JSON.stringify(st));
  }
  const tab = new Tab(await new Session(t.webSocketDebuggerUrl).open());
  await tab.prepare();
  return tab;
}
// Výmena karty za novú (uvoľnenie pamäte): najprv nové okno na pozadí, až potom sa staré zatvorí – Chrome nikdy neostane
// bez okna automatu. Prihlásenie ostáva (rovnaký profil).
async function recycleTab(name, old) {
  let st = {};
  try { st = JSON.parse(fs.readFileSync(STATE, 'utf8')); } catch (_) {}
  const oldId = (st.tabs || {})[name];
  const t = await newWindowTab(cfg.base, true);
  const tab = new Tab(await new Session(t.webSocketDebuggerUrl).open());
  await tab.prepare();
  st.tabs = {...(st.tabs || {}), [name]: t.id};
  fs.writeFileSync(STATE, JSON.stringify(st));
  try { old.s.close(); } catch (_) {}
  if (oldId && oldId !== t.id) await closeTab(cfg.base, oldId).catch(() => {});
  say('Karta „' + name + '“: nové okno (uvoľnenie pamäte).');
  return tab;
}

async function session(planner) {
  await version(cfg.base);
  const names = ['fast', 'lists', 'detail3', 'detail4'].slice(0, cfg.tabs), tabs = {};
  for (const n of names) tabs[n] = await ownTab(n);
  stats.connected = true; stats.lanes = {};
  say('Pripojené na Chrome. Kariet: ' + names.length + ' (1: overenia tipov a detaily, 2: zoznamy, 3: zoznamy + detaily, 4: detaily).');
  let stop = false;
  const lane = name => runLane({name, planner, plan: () => plan, tab: tabs[name], domSrc, now, sleep, upload, stats, log, shot, dump, dumpWrite, dumpDone, paused, minGap: cfg.minGap, altAh: cfg.altAh, altStat, standalone: cfg.standalone, expand: cfg.standalone ? cfg.expand : [],
    gcEvery: cfg.gcEvery, recycleSec: cfg.recycleMin * 60, recycle: async () => { const nt = await recycleTab(name, tabs[name]); tabs[name] = nt; return nt; },
    stopped: () => stop || !!stats.stop, stopAll: reason => { stats.stop = reason; }});
  const results = await Promise.all(names.map(n => lane(n).catch(() => 'closed').finally(() => { stop = true; })));
  for (const t of Object.values(tabs)) t.s.close();
  stats.connected = false;
  return results;
}

// Samoobnova: keď sa zmení súbor programu (nahrá sa nová verzia), program skončí s kódom 75 a spúšťací súbor ho hneď
// spustí znova – nikto nemusí nič zatvárať. Okno Chrome zostáva otvorené.
const SELF = ['main.mjs', 'core.mjs', 'cdp.mjs'].map(f => path.join(HERE, f));
const mtimes = () => SELF.map(f => { try { return fs.statSync(f).mtimeMs; } catch (_) { return 0; } }).join(',');
const startMtimes = mtimes();
setInterval(() => { if (mtimes() !== startMtimes) { say('Našiel som novú verziu programu – spúšťam znova.'); process.exit(75); } }, 5000);

async function main() {
  domSrc();
  const planner = cfg.standalone ? new StandalonePlanner(() => plan, now, {detailHours: cfg.detailHours, skip: cfg.skip, serverTargets: cfg.serverTargets, sports: cfg.sports}) : new Planner(() => plan, now);
  say('Bet365 automat', VERSION, '· server', cfg.server, '· Chrome', cfg.base, cfg.standalone ? '· NEZÁVISLÝ režim (plán si zostavuje sám)' : '· plán zo servera');
  if (cfg.standalone) {
    // Stav nezávislého režimu (katalóg líg, kedy bola ktorá liga čítaná, známe zápasy) prežije reštart programu.
    const SFILE = path.join(HERE, 'standalone.json');
    try { planner.load(JSON.parse(fs.readFileSync(SFILE, 'utf8'))); } catch (_) {}
    let saved = 0;
    setInterval(() => { if (planner.changed > saved) { saved = now(); try { fs.writeFileSync(SFILE + '.tmp', JSON.stringify(planner.dump())); fs.renameSync(SFILE + '.tmp', SFILE); } catch (_) {} } }, 30000);
  }
  setInterval(loadPlan, 1000); loadPlan();
  setInterval(flush, 250);
  setInterval(() => heartbeat(planner), 9000);
  setInterval(() => {
    const l = stats.lanes, s = cfg.standalone ? planner.stats() : null;
    say(`navštívené ${stats.done} (overenia ${stats.verifies}, zoznamy ${stats.lists_done}) · vynechané ${stats.skipped}` +
      (s ? ` · ligy a turnaje: ${s.ok} so zápasmi (tenis ${s.tennis}), ${s.empty} prázdnych, ${s.fresh} nových · futbalové zápasy: ${s.fixtures} (do 24 h ${s.soon})` : '') +
      ` · karta 1: ${l.fast?.reason || '–'} · karta 2: ${l.lists?.reason || '–'}` + (l.detail3 ? ` · karta 3: ${l.detail3.reason}` : '') + (stats.lastSkip ? ' · naposledy vynechané: ' + stats.lastSkip : ''));
    // Stav pre kontrolu bez čierneho okna (žiadne tajné údaje): čo program robí a či server dáta prijíma.
    try { fs.writeFileSync(path.join(HERE, 'status.json'), JSON.stringify({at: Math.round(now()), version: VERSION, standalone: cfg.standalone, plan_age: plan.at ? Math.round(now() - plan.at) : null,
      done: stats.done, skipped: stats.skipped, verifies: stats.verifies, lists_done: stats.lists_done, stop: stats.stop, connected: stats.connected, last_skip: stats.lastSkip,
      lanes: Object.fromEntries(Object.entries(l).map(([k, v]) => [k, v.reason])), upload: {queue: up.queue.length, last_ok_age: up.last ? Math.round(now() - up.last) : null, errors: up.errors, error: up.error}, plan: s})); } catch (_) {}
  }, 30000);
  let downSince = 0;
  for (;;) {
    if (stats.stop) {      // blokácia / výzva na overenie: nič neskúšať, čakať na človeka
      say('⛔ ZASTAVENÉ:', stats.stop, '– po kontrole okna Bet365 tento program zavri a spusti znova.');
      await heartbeat(planner); await sleep(60000); continue;
    }
    try {
      const res = await session(planner);
      downSince = 0;
      if (res.includes('failed') && !stats.stop) stats.stop = 'Stránky Bet365 sa nenačítavajú; skontroluj okno Bet365';
      else if (!stats.stop) say('Karta bola zatvorená alebo Chrome skončil – skúsim sa pripojiť znova.');
    } catch (e) {
      stats.connected = false;
      // Chrome minútu nebeží (spadol / zavretý): spúšťací súbor na Windows ho vie spustiť znova (kód 76). Inde len čakáme.
      if (!downSince) downSince = now();
      if (process.env.SUREBET_RELAUNCH === '1' && now() - downSince >= 60) { say('Chrome automatu minútu nebeží – žiadam spúšťací súbor o nové spustenie.'); process.exit(76); }
      say('Chrome s ladiacim portom nie je dostupný (' + (e.message || e) + '). Spusti bet365-automat.command (Mac) alebo bet365-automat.cmd (Windows); skúšam znova o 5 s.');
    }
    await sleep(5000);
  }
}
main().catch(e => { console.error(e.message || e); process.exit(1); });
