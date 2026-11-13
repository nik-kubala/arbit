// Samostatný Bet365 automat: ovláda DVE vlastné karty v Chrome, ktorý si používateľ spustil s ladiacim portom
// (bet365-automat.command). Číta plán zo servera (/api/ingest-wanted) a posiela prečítané kurzy na /api/ingest –
// rovnako ako rozšírenie, server sa nemení. Spustenie: node main.mjs
import fs from 'node:fs';
import path from 'node:path';
import zlib from 'node:zlib';
import {fileURLToPath} from 'node:url';
import {closeTab, listTabs, newWindowTab, Session, Tab, version} from './cdp.mjs';
import {Planner, StandalonePlanner, runLane} from './core.mjs';
import {NikeCollector, NIKE_HOME} from './nike.mjs';
import {DoxxCollector, DOXX_HOME} from './doxx.mjs';
import {FortunaCollector, FORTUNA_HOME} from './fortuna.mjs';
import {TipsportCollector, TIPSPORT_HOME} from './tipsport.mjs';
import {TiposCollector, SITES as TIPOS_SITES, tokenOf} from './tipos.mjs';
import {ChanceCollector, CHANCE_HOME} from './chance.mjs';
import {StakeCollector, STAKE_HOME} from './stake.mjs';

const VERSION = 'cdp-1.9.0';
const HERE = path.dirname(fileURLToPath(import.meta.url));
const now = () => Date.now() / 1000;
const sleep = ms => new Promise(r => setTimeout(r, ms));
// Hlásenia programu idú do okna aj do súboru automat.log (to isté, čo vidno v okne) – dá sa prečítať aj bez pohľadu na okno.
const OUT = path.join(HERE, 'automat.log');
const say = (...a) => {
  const line = new Date().toLocaleTimeString('sk-SK') + ' ' + a.map(x => typeof x === 'string' ? x : String(x)).join(' ');
  console.log(line);
  try { if (fs.statSync(OUT).size > 1e6) fs.renameSync(OUT, OUT + '.1'); } catch (_) {}
  fs.appendFile(OUT, line + '\n', () => {});
};

function loadConfig() {
  let c = {};
  try { c = JSON.parse(fs.readFileSync(path.join(HERE, 'config.json'), 'utf8')); } catch (_) {}
  const server = String(process.env.SUREBET_SERVER || c.server || '').replace(/\/$/, '');
  const token = String(process.env.SUREBET_TOKEN || c.token || '');
  if (!/^https?:\/\/[^\s]+$/.test(server) || !token) throw new Error('Chýba adresa servera alebo token (config.json). Spusti bet365-automat.command (Mac) alebo bet365-automat.cmd (Windows).');
  const port = Number(process.env.SUREBET_CDP_PORT || c.port) || 9222;
  // Čo má program zbierať: "sites": ["bet365", "nike"] v config.json (predvolene oboje).
  const sites = (Array.isArray(c.sites) ? c.sites : String(process.env.SUREBET_SITES || 'bet365,nike').split(',')).map(x => String(x).trim().toLowerCase()).filter(Boolean);
  return {server, token, sites, raw: c, base: 'http://127.0.0.1:' + port, minGap: Math.min(60, Math.max(3, Number(c.min_gap_sec) || 4)),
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
// Záznam na backtest (voliteľné, config.json: "record_sec": 120): raz za record_sec uloží do priečinka record/ posledné odpovede
// vlastných zberačov (to isté, čo ide na server) ako jeden .json.gz – dá sa nimi prehrať kód ľubovoľnej vetvy bez zmeny servera.
// Sám sa vypne po record_minutes (predvolene 45) a drží najviac 40 súborov. Na zber ani na odosielanie nemá vplyv.
const REC = {sec: Math.max(0, Number(cfg.raw.record_sec) || 0), until: now() + 60 * Math.min(240, Number(cfg.raw.record_minutes) || 45), last: new Map()};
const recKeep = item => { if (REC.sec && now() < REC.until && item && item.data && !/__surebet_/.test(item.url || '')) REC.last.set(item.url + '|' + JSON.stringify(item.body ?? null), {url: item.url, body: item.body ?? null, data: item.data, ts: item.captured_at || now()}); };
function recDump() {
  if (!REC.sec || now() >= REC.until || !REC.last.size) return;
  try {
    const t = now(), dir = path.join(HERE, 'record');
    for (const [k, v] of REC.last) if (t - v.ts > 660) REC.last.delete(k);
    fs.mkdirSync(dir, {recursive: true});
    const tmp = path.join(dir, 'snap.tmp'), fail = e => say('Záznam na backtest zlyhal:', (e && e.message) || e);
    // stlačenie aj zápis bežia mimo hlavného vlákna, aby záznam nebrzdil plánovanie požiadaviek
    zlib.gzip(JSON.stringify({at: t, items: [...REC.last.values()]}), (e, buf) => e ? fail(e) : fs.writeFile(tmp, buf, e2 => e2 ? fail(e2) : fs.rename(tmp, path.join(dir, 'snap-' + Math.round(t) + '.json.gz'), e3 => {
      if (e3) return fail(e3);
      try { for (const f of fs.readdirSync(dir).filter(f => /^snap-\d+\.json\.gz$/.test(f)).sort().slice(0, -40)) fs.unlinkSync(path.join(dir, f)); } catch (_) {}
    })));
  } catch (e) { say('Záznam na backtest zlyhal:', e.message || e); }
}
if (REC.sec) setInterval(recDump, REC.sec * 1000);
const upload = async item => { recKeep(item); up.queue.push(item); await flush(); };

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
// Zápisy do state.json idú po jednom: zberače štartujú naraz a bez zámku si navzájom prepísali čísla kariet –
// po reštarte potom program svoje okná nenašiel, otvoril nové a staré ostali visieť (12. 11. 2026).
let tabLock = Promise.resolve();
function locked(fn) { const p = tabLock.then(fn); tabLock = p.catch(() => {}); return p; }
const ownTab = name => locked(() => ownTabRaw(name));
const recycleTab = (name, old) => locked(() => recycleTabRaw(name, old));
async function ownTabRaw(name) {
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
async function recycleTabRaw(name, old) {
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

// --- Niké: vlastná karta na nike.sk, požiadavky vykonáva stránka, plánuje ich tento program (nike.mjs).
const nike = {collector: null, connected: false};
async function nikeLoop() {
  const stateFile = path.join(HERE, 'nike-state.json');
  const d = {now, sleep, upload, plan: () => plan, say, cfg: cfg.raw,
    load: () => { try { return JSON.parse(fs.readFileSync(stateFile, 'utf8')); } catch (_) { return {}; } },
    save: o => { try { fs.writeFileSync(stateFile, JSON.stringify(o)); } catch (_) {} }};
  for (;;) {
    let tab = null;
    try {
      await version(cfg.base);
      tab = await ownTab('nike');
      await tab.navigate(NIKE_HOME);
      await sleep(8000);                         // nech sa stránka najprv sama načíta
      const col = new NikeCollector({...d, evalAsync: e => tab.evaluateAsync(e, 30000)});
      nike.collector = col; nike.connected = true;
      say('Niké: karta pripravená, zber beží (tempo najviac ' + col.rate.toFixed(1) + '/s, zoznamy každých ' + col.roundSec + ' s).');
      const why = await col.run(() => tab.closed);
      say(why === 'page' ? 'Niké: stránka neodpovedá – otváram ju znova.' : 'Niké: karta bola zatvorená – otvorím novú.');
    } catch (e) {
      if (nike.connected) say('Niké: spojenie s Chrome sa prerušilo (' + (e.message || e) + ') – skúšam znova.');
    }
    nike.connected = false;
    try { tab && tab.s.close(); } catch (_) {}
    await sleep(5000);
  }
}

// --- Fortuna, DOXXbet: vlastná karta na stránke stávkovky, rovnaký postup ako pri Niké (fortuna.mjs, doxx.mjs).
const fortuna = {collector: null, connected: false}, doxx = {collector: null, connected: false};
async function siteLoop(box, key, label, home, Collector) {
  const stateFile = path.join(HERE, key + '-state.json');
  const d = {now, sleep, upload, plan: () => plan, say, cfg: cfg.raw,
    load: () => { try { return JSON.parse(fs.readFileSync(stateFile, 'utf8')); } catch (_) { return {}; } },
    save: o => { try { fs.writeFileSync(stateFile, JSON.stringify(o)); } catch (_) {} }};
  for (;;) {
    let tab = null;
    try {
      await version(cfg.base);
      tab = await ownTab(key);
      await tab.navigate(home);
      await sleep(8000);
      const col = new Collector({...d, evalAsync: e => tab.evaluateAsync(e, 35000)});
      box.collector = col; box.connected = true;
      say(label + ': karta pripravená, zber beží (tempo najviac ' + col.rate.toFixed(1) + '/s, zoznamy každých ' + col.roundSec + ' s).');
      const why = await col.run(() => tab.closed);
      say(label + (why === 'page' ? ': stránka neodpovedá – otváram ju znova.' : ': karta bola zatvorená – otvorím novú.'));
    } catch (e) {
      if (box.connected) say(label + ': spojenie s Chrome sa prerušilo (' + (e.message || e) + ') – skúšam znova.');
    }
    box.connected = false;
    try { tab && tab.s.close(); } catch (_) {}
    await sleep(5000);
  }
}

// --- Tipsport: neprihlásená karta na tipsport.sk, jedna požiadavka naraz, najviac 1/s (tipsport.mjs).
const tipsport = {collector: null, connected: false};
let verify = {};
async function loadVerify() {
  try { const r = await api('/api/ingest-verify'); if (r.ok) verify = await r.json(); } catch (_) {}
}
async function tipsportLoop() {
  const stateFile = path.join(HERE, 'tipsport-state.json');
  const d = {now, sleep, upload, plan: () => plan, verify: () => verify, say, cfg: cfg.raw, partner: () => chance.collector,
    load: () => { try { return JSON.parse(fs.readFileSync(stateFile, 'utf8')); } catch (_) { return {}; } },
    save: o => { try { fs.writeFileSync(stateFile, JSON.stringify(o)); } catch (_) {} }};
  setInterval(loadVerify, 2000);
  for (;;) {
    let tab = null;
    try {
      await version(cfg.base);
      tab = await ownTab('tipsport');
      await tab.navigate(TIPSPORT_HOME);
      await sleep(8000);
      const col = new TipsportCollector({...d, evalAsync: e => tab.evaluateAsync(e, 30000)});
      tipsport.collector = col; tipsport.connected = true;
      say('Tipsport: karta pripravená, zber beží (najviac ' + col.rate.toFixed(2) + ' požiadavky/s, zoznam športu každých ' + col.listSec + ' s).');
      const why = await col.run(() => tab.closed);
      say(why === 'page' ? 'Tipsport: stránka neodpovedá – otváram ju znova.' : 'Tipsport: karta bola zatvorená – otvorím novú.');
    } catch (e) {
      if (tipsport.connected) say('Tipsport: spojenie s Chrome sa prerušilo (' + (e.message || e) + ') – skúšam znova.');
    }
    tipsport.connected = false;
    try { tab && tab.s.close(); } catch (_) {}
    await sleep(5000);
  }
}

// --- Chance: druhý kanál k Tipsportu (chance.mjs) – tie isté zápasy a kurzy, sťahuje časť detailov. Beží len spolu s Tipsportom.
const chance = {collector: null, connected: false};
async function chanceLoop() {
  const stateFile = path.join(path.dirname(STATE), 'chance-state.json');
  const d = {now, sleep, upload, plan: () => plan, say, cfg: cfg.raw, primary: () => (tipsport.connected ? tipsport.collector : null),
    load: () => { try { return JSON.parse(fs.readFileSync(stateFile, 'utf8')); } catch (_) { return {}; } },
    save: o => { try { fs.writeFileSync(stateFile, JSON.stringify(o)); } catch (_) {} }};
  for (;;) {
    let tab = null;
    try {
      await version(cfg.base);
      tab = await ownTab('chance');
      await tab.navigate(CHANCE_HOME);
      await sleep(8000);
      const col = new ChanceCollector({...d, evalAsync: e => tab.evaluateAsync(e, 30000)});
      chance.collector = col; chance.connected = true;
      say('Chance (druhý kanál Tipsportu): karta pripravená, najviac 1 požiadavka za ' + (1 / col.rate).toFixed(1) + ' s, spárované zápasy od ' + (col.from + 1) + '. miesta s nepárnym číslom.');
      const why = await col.run(() => tab.closed);
      say(why === 'page' ? 'Chance: stránka neodpovedá – otváram ju znova.' : 'Chance: karta bola zatvorená – otvorím novú.');
    } catch (e) {
      if (chance.connected) say('Chance: spojenie s Chrome sa prerušilo (' + (e.message || e) + ') – skúšam znova.');
      else if (!chance.told) { chance.told = true; say('Chance: kartu sa nepodarilo pripraviť (' + (e.message || e) + ') – skúšam znova každých 5 s.'); }
    }
    chance.connected = false; chance.collector = null;      // kým kanál nebeží, všetko berie Tipsport
    try { tab && tab.s.close(); } catch (_) {}
    await sleep(5000);
  }
}

// --- Tipos: neprihlásená karta na tipkurz.etipos.sk, jedna požiadavka naraz (tipos.mjs).
// Kľúč relácie stránka posiela v každej svojej požiadavke na /WebServices/ – program ho len číta z jej vlastnej prevádzky
// (udalosť prehliadača „požiadavka odoslaná“), nikam ho neukladá a používa ho iba v tej istej stránke.
const stake = {collector: null, connected: false};
const tipos = {collector: null, connected: false}, synottip = {collector: null, connected: false};
// Skúška pred nasadením servera: súbor tipos-wanted.json = zoznam čísel zápasov (najviac 400), ktorým sa má sťahovať detail,
// kým ich server sám neposiela v pláne. Bez súboru (alebo s prázdnym zoznamom) platí len plán servera.
const TIPOS_EXTRA = {file: path.join(path.dirname(STATE), 'tipos-wanted.json'), ids: [], at: 0};
function tiposPlan() {
  if (now() - TIPOS_EXTRA.at > 10) {
    TIPOS_EXTRA.at = now();
    try { const j = JSON.parse(fs.readFileSync(TIPOS_EXTRA.file, 'utf8')); TIPOS_EXTRA.ids = Array.isArray(j) ? j.slice(0, 400).map(String).filter(x => /^\d+$/.test(x)) : []; }
    catch (_) { TIPOS_EXTRA.ids = []; }
  }
  if (!TIPOS_EXTRA.ids.length) return plan;
  const w = (plan && plan.wanted) || {};
  return {...plan, wanted: {...w, tipos: [...new Set([...(Array.isArray(w.tipos) ? w.tipos.map(String) : []), ...TIPOS_EXTRA.ids])]}};
}
// Rovnaká slučka pre Tipos aj Synottip (rovnaký systém ponuky, tipos.mjs); S = jedna zo stránok v TIPOS_SITES.
async function tiposLoop(S = TIPOS_SITES.tipos, holder = tipos) {
  const stateFile = path.join(path.dirname(STATE), S.site + '-state.json');      // vedľa state.json (bežne priečinok programu)
  const d = {now, sleep, upload, plan: S.site === 'tipos' ? tiposPlan : () => plan, say, cfg: cfg.raw, site: S,
    load: () => { try { return JSON.parse(fs.readFileSync(stateFile, 'utf8')); } catch (_) { return {}; } },
    save: o => { try { fs.writeFileSync(stateFile, JSON.stringify(o)); } catch (_) {} }};
  for (;;) {
    let tab = null;
    try {
      await version(cfg.base);
      tab = await ownTab(S.site);
      const sess = {tok: '', lang: 17};
      tab.s.on('Network.requestWillBeSent', p => {
        const r = (p && p.request) || {};
        if (!r.postData || !(r.url || '').startsWith(S.origin + '/WebServices/')) return;
        const t = tokenOf(r.postData);
        if (t) { sess.tok = t.tok; sess.lang = t.lang; }
      });
      await tab.s.send('Network.enable', {maxPostDataSize: 65536}).catch(() => {});
      await tab.navigate(S.origin + '/');
      await sleep(8000);                         // nech sa stránka najprv sama načíta
      const col = new TiposCollector({...d, evalAsync: e => tab.evaluateAsync(e, 30000), token: () => (sess.tok ? sess : null)});
      holder.collector = col; holder.connected = true;
      say(S.label + ': karta pripravená, zber beží (najviac ' + col.rate.toFixed(1) + ' požiadavky/s, zoznam športu každých ' + col.listSec + ' s).');
      const why = await col.run(() => tab.closed);
      say(why === 'page' ? S.label + ': stránka neodpovedá alebo jej relácia vypršala – otváram ju znova.' : S.label + ': karta bola zatvorená – otvorím novú.');
    } catch (e) {
      if (holder.connected) say(S.label + ': spojenie s Chrome sa prerušilo (' + (e.message || e) + ') – skúšam znova.');
      else if (!holder.told) { holder.told = true; say(S.label + ': kartu sa nepodarilo pripraviť (' + (e.message || e) + ') – skúšam znova každých 5 s.'); }
    }
    holder.connected = false;
    try { tab && tab.s.close(); } catch (_) {}
    await sleep(5000);
  }
}

// Samoobnova: keď sa zmení súbor programu (nahrá sa nová verzia), program skončí s kódom 75 a spúšťací súbor ho hneď
// spustí znova – nikto nemusí nič zatvárať. Okno Chrome zostáva otvorené.
const SELF = ['main.mjs', 'core.mjs', 'cdp.mjs', 'nike.mjs', 'tipsport.mjs', 'fortuna.mjs', 'doxx.mjs', 'tipos.mjs', 'chance.mjs', 'stake.mjs'].map(f => path.join(HERE, f));
const mtimes = () => SELF.map(f => { try { return fs.statSync(f).mtimeMs; } catch (_) { return 0; } }).join(',');
const startMtimes = mtimes();
// Zastavenie na diaľku: súbor stop.txt s obsahom „1“ -> program skončí (spúšťací súbor ho už znova nespustí).
const STOP = path.join(HERE, 'stop.txt');
setInterval(() => { try { if (fs.readFileSync(STOP, 'utf8').trim() === '1') { fs.writeFileSync(STOP, '0'); say('Zastavené na požiadanie (stop.txt). Okná Bet365 môžeš zavrieť.'); process.exit(0); } } catch (_) {} }, 3000);
setInterval(() => { if (mtimes() !== startMtimes) { say('Našiel som novú verziu programu – spúšťam znova.'); process.exit(75); } }, 5000);

async function main() {
  const b365 = cfg.sites.includes('bet365');
  if (b365) domSrc();
  const planner = cfg.standalone ? new StandalonePlanner(() => plan, now, {detailHours: cfg.detailHours, skip: cfg.skip, serverTargets: cfg.serverTargets, sports: cfg.sports, hints: cfg.raw.server_hints !== false}) : new Planner(() => plan, now);
  say('Automat', VERSION, '· zbiera:', cfg.sites.join(', '), '· server', cfg.server, '· Chrome', cfg.base, cfg.standalone ? '· Bet365 NEZÁVISLÝ režim (plán si zostavuje sám)' : '· Bet365 plán zo servera');
  if (cfg.sites.includes('nike')) nikeLoop();
  if (cfg.sites.includes('tipsport')) tipsportLoop();
  if (cfg.sites.includes('fortuna')) siteLoop(fortuna, 'fortuna', 'Fortuna', FORTUNA_HOME, FortunaCollector);
  if (cfg.sites.includes('doxxbet')) siteLoop(doxx, 'doxxbet', 'DOXXbet', DOXX_HOME, DoxxCollector);
  if (cfg.sites.includes('tipos')) tiposLoop();
  if (cfg.sites.includes('stake')) siteLoop(stake, 'stake', 'Stake', STAKE_HOME, StakeCollector);      // 13. 11. 2026: len prematch, len čo ponúkajú aj SK stávkovky
  // Synottip beží spolu s Tiposom (rovnaký zberač); vypnutie: "synottip": false v config.json. Samostatne: "synottip" v sites.
  if (cfg.sites.includes('synottip') || (cfg.sites.includes('tipos') && cfg.raw.synottip !== false)) tiposLoop(TIPOS_SITES.synottip, synottip);
  if (cfg.sites.includes('chance') && cfg.sites.includes('tipsport')) chanceLoop();
  if (cfg.standalone && b365) {
    // Stav nezávislého režimu (katalóg líg, kedy bola ktorá liga čítaná, známe zápasy) prežije reštart programu.
    const SFILE = path.join(HERE, 'standalone.json');
    try { planner.load(JSON.parse(fs.readFileSync(SFILE, 'utf8'))); } catch (_) {}
    let saved = 0;
    setInterval(() => { if (planner.changed > saved) { saved = now(); try { fs.writeFileSync(SFILE + '.tmp', JSON.stringify(planner.dump())); fs.renameSync(SFILE + '.tmp', SFILE); } catch (_) {} } }, 30000);
  }
  setInterval(loadPlan, 1000); loadPlan();
  setInterval(flush, 250);
  if (b365) setInterval(() => heartbeat(planner), 9000);      // hlásenie „cdp“ uspí Bet365 automat v rozšírení – len keď Bet365 naozaj čítame
  setInterval(() => {
    const l = stats.lanes, c = nike.collector, tc = tipsport.collector, s = cfg.standalone && b365 ? planner.stats() : null;
    const fc = fortuna.collector;
    const cc = chance.collector;
    if (cc) say(`Chance: detailov ${cc.stat.details} · chyby ${cc.stat.fail + cc.stat.timeout} · tempo ${cc.rate.toFixed(2)}/s` + (cc.blocked() ? ' · ⛔ stojí ešte ' + Math.round((cc.blockedUntil - now()) / 60) + ' min' : cc.healthy() ? '' : ' · nepracuje (všetko berie Tipsport)'));
    for (const oc of [tipos.collector, synottip.collector]) if (oc) say(`${oc.S.label}: požiadaviek ${oc.stat.ok} (zoznamy ${oc.stat.lists}, detaily ${oc.stat.details}) · zápasov v zoznamoch ${oc.events} · chyby ${oc.stat.fail + oc.stat.timeout}` +
      ` · tempo ${oc.rate.toFixed(1)}/s` + (oc.blocked() ? ' · ⛔ stojí ešte ' + Math.round((oc.blockedUntil - now()) / 60) + ' min' : '') + (oc.stat.err ? ' · ' + oc.stat.err : ''));
    const sk = stake.collector;
    if (sk) say(`Stake: požiadaviek ${sk.stat.ok} (prehľady ${sk.stat.lists}, kurzy turnajov ${sk.stat.details}) · turnajov v pláne ${sk.wanted().length} · chyby ${sk.stat.fail + sk.stat.timeout}` +
      ` · tempo ${sk.rate.toFixed(1)}/s` + (sk.blocked() ? ' · ⛔ stojí ešte ' + Math.round((sk.blockedUntil - now()) / 60) + ' min' : '') + (sk.stat.err ? ' · ' + sk.stat.err : ''));
    if (fc) say(`Fortuna: požiadaviek ${fc.stat.ok} (zoznamy ${fc.stat.lists}, detaily ${fc.stat.details}) · zápasov ${fc.stat.events} · chyby ${fc.stat.fail + fc.stat.timeout}` +
      ` · tempo ${fc.rate.toFixed(1)}/s` + (fc.blocked() ? ' · ⛔ blokované ešte ' + Math.round((fc.blockedUntil - now()) / 60) + ' min' : ''));
    const dc = doxx.collector;
    if (dc) say(`DOXXbet: požiadaviek ${dc.stat.ok} (zoznamy ${dc.stat.lists}, detaily ${dc.stat.details}) · zápasov ${dc.stat.events} · chyby ${dc.stat.fail + dc.stat.timeout}` +
      ` · tempo ${dc.rate.toFixed(1)}/s` + (dc.blocked() ? ' · ⛔ blokované ešte ' + Math.round((dc.blockedUntil - now()) / 60) + ' min' : ''));
    if (tc) say(`Tipsport: požiadaviek ${tc.stat.ok} (zoznamy ${tc.stat.lists}, detaily ${tc.stat.details}, overenia ${tc.stat.verifies}) · zápasov v zoznamoch ${tc.events} · chyby ${tc.stat.fail + tc.stat.timeout}` +
      ` · tempo ${tc.rate.toFixed(2)}/s` + (tc.blocked() ? ' · ⛔ blokované ešte ' + Math.round((tc.blockedUntil - now()) / 60) + ' min' : ''));
    if (c) say(`Niké: požiadaviek ${c.stat.ok} (zoznamy ${c.stat.lists}, detaily ${c.stat.details}) · zápasov v zoznamoch ${c.stat.events} · chyby ${c.stat.fail + c.stat.timeout}` +
      ` · tempo ${c.rate.toFixed(1)}/s` + (c.blocked() ? ' · ⛔ blokované ešte ' + Math.round((c.blockedUntil - now()) / 60) + ' min' : ''));
    if (b365) say(`navštívené ${stats.done} (overenia ${stats.verifies}, zoznamy ${stats.lists_done}) · vynechané ${stats.skipped}` +
      (s ? ` · ligy a turnaje: ${s.ok} so zápasmi (tenis ${s.tennis}), ${s.empty} prázdnych, ${s.fresh} nových · futbalové zápasy: ${s.fixtures} (do 24 h ${s.soon}) · obsah Bet365: ${s.content}` : '') +
      ` · karta 1: ${l.fast?.reason || '–'} · karta 2: ${l.lists?.reason || '–'}` + (l.detail3 ? ` · karta 3: ${l.detail3.reason}` : '') + (stats.lastSkip ? ' · naposledy vynechané: ' + stats.lastSkip : ''));
    // Stav pre kontrolu bez čierneho okna (žiadne tajné údaje): čo program robí a či server dáta prijíma.
    try { fs.writeFileSync(path.join(HERE, 'status.json'), JSON.stringify({at: Math.round(now()), version: VERSION, standalone: cfg.standalone, plan_age: plan.at ? Math.round(now() - plan.at) : null,
      done: stats.done, skipped: stats.skipped, verifies: stats.verifies, lists_done: stats.lists_done, stop: stats.stop, connected: stats.connected, last_skip: stats.lastSkip,
      lanes: Object.fromEntries(Object.entries(l).map(([k, v]) => [k, v.reason])), upload: {queue: up.queue.length, last_ok_age: up.last ? Math.round(now() - up.last) : null, errors: up.errors, error: up.error}, plan: s})); } catch (_) {}
  }, 30000);
  let downSince = 0;
  for (;;) {
    if (!b365) { await sleep(60000); continue; }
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
