// Samostatný Bet365 automat: ovláda DVE vlastné karty v Chrome, ktorý si používateľ spustil s ladiacim portom
// (bet365-automat.command). Číta plán zo servera (/api/ingest-wanted) a posiela prečítané kurzy na /api/ingest –
// rovnako ako rozšírenie, server sa nemení. Spustenie: node main.mjs
import fs from 'node:fs';
import path from 'node:path';
import zlib from 'node:zlib';
import {randomUUID} from 'node:crypto';
import {fileURLToPath} from 'node:url';
import {closeTab, listTabs, newWindowTab, Session, Tab, version} from './cdp.mjs';
import {Planner, StandalonePlanner, runLane} from './core.mjs';
import {NikeCollector, NIKE_HOME, NIKE_ORIGIN} from './nike.mjs';
import {DoxxCollector, DOXX_HOME, DOXX_ORIGIN} from './doxx.mjs';
import {FortunaCollector, FORTUNA_HOME, FORTUNA_ORIGIN} from './fortuna.mjs';
import {TipsportCollector, TIPSPORT_ORIGIN, TIPSPORT_HOME} from './tipsport.mjs';
import {ChanceCollector, CHANCE_ORIGIN, CHANCE_HOME} from './chance.mjs';
import {assertTipsportRoute, gatewayVerification, tipsportRetries} from './tipsport-gateway.mjs';
import {TiposCollector, SITES as TIPOS_SITES} from './tipos.mjs';
import {SynottipAuth401} from './synottip-auth401.mjs';
import {observeSynottipDocument} from './synottip-document.mjs';
import {StakeCollector, STAKE_HOME, STAKE_ORIGIN} from './stake.mjs';
import {createSiteQueueRouter} from './queue.mjs';
import {createMeter, NETWORK_PARAMS} from './traffic.mjs';
import {createPlanGate, createDenialStore, createMarkerPoster, markerSite, receiverBlocks} from './plan.mjs';
import {rateDisabled} from './adaptive-rate.mjs';
import {attachProxyAuth, resolveSiteProxy} from './proxy.mjs';
import {createStakeLifecycle, isStakeOddsItem, isServerGeneration, acceptOddsCapture, createEpisodeClaimer, STAKE_HOST_RE} from './stake-lifecycle.mjs';
import {automationSites, loadBookmakerConfig, DEFAULT_BUDGETS_PATH} from './bookmaker-config.mjs';
import {BUDGET_SITES, createBudgetPermit, coopReady, coopBootRefused, networkPacedConfirmed, feedBackground, centralRateCfg, centralBlocked, admitType, siteQueueBudget, globalQueueBudget} from './browser-budget.mjs';
import {ResourceLedger} from './resource-ledger.mjs';
import {wireTransportTiming} from './transport-timing.mjs';
import {TargetResources} from './target-resources.mjs';
const VERSION = 'cdp-1.11.0';
const HERE = path.dirname(fileURLToPath(import.meta.url));
// Všetky zapisované súbory idú do SUREBET_DATA_DIR (na serveri mimo priečinka programu); bez nej ako doteraz vedľa programu.
const DATA = process.env.SUREBET_DATA_DIR ? path.resolve(process.env.SUREBET_DATA_DIR) : HERE;
try { fs.mkdirSync(DATA, {recursive: true}); } catch (_) {}
const CONF = process.env.SUREBET_CONFIG || path.join(HERE, 'config.json');       // cesta k config.json
const now = () => Date.now() / 1000;
const sleep = ms => new Promise(r => setTimeout(r, ms));
// Hlásenia programu idú do okna aj do súboru automat.log (to isté, čo vidno v okne) – dá sa prečítať aj bez pohľadu na okno.
const OUT = path.join(DATA, 'automat.log');
const say = (...a) => {
  const line = new Date().toLocaleTimeString('sk-SK') + ' ' + a.map(x => typeof x === 'string' ? x : String(x)).join(' ');
  console.log(line);
  try { if (fs.statSync(OUT).size > 1e6) fs.renameSync(OUT, OUT + '.1'); } catch (_) {}
  fs.appendFile(OUT, line + '\n', () => {});
};

function loadConfig() {
  let c = {};
  try { c = JSON.parse(fs.readFileSync(CONF, 'utf8')); } catch (_) {}
  const server = String(process.env.SUREBET_SERVER || c.server || '').replace(/\/$/, '');
  const token = String(process.env.SUREBET_TOKEN || c.token || '');
  // Meno automatu (brána ho vidí v hlavičke X-Surebet-Automat); brána prijme len [A-Za-z0-9_.-]{1,32}.
  const name = String(process.env.SUREBET_NAME || '').slice(0, 32);
  if (!/^https?:\/\/[^\s]+$/.test(server) || !token) throw new Error('Chýba adresa servera alebo token (config.json). Spusti bet365-automat.command (Mac) alebo bet365-automat.cmd (Windows).');
  const port = Number(process.env.SUREBET_CDP_PORT || c.port) || 9222;
  // Čo má program zbierať: "sites": ["bet365", "nike"] v config.json (predvolene oboje).
  const requested = (Array.isArray(c.sites) ? c.sites : String(process.env.SUREBET_SITES || 'bet365,nike').split(',')).map(x => String(x).trim().toLowerCase()).filter(Boolean);
  const centralPath = process.env.SUREBET_BOOKMAKERS_CONFIG || c.bookmakers_config;
  const central = centralPath ? loadBookmakerConfig({configPath: centralPath}).bookmakers : null;
  if (central) c.bookmakers_config = centralPath;
  const sites = automationSites(central, requested, name === 'prematch');
  return {server, token, name, sites, central, raw: c, base: 'http://127.0.0.1:' + port, minGap: Math.min(60, Math.max(3, Number(c.min_gap_sec) || 4)),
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
// Plán brány (zoznam zakázaných stránok) sa prijíma len čerstvý a úplný – bez neho sa nezbiera (plan.mjs).
// `SUREBET_REQUIRE_PLAN=1` = vopred vieme, že server je brána; starý panel sa spozná podľa chýbajúceho `disabled`.
const GATE = createPlanGate({now, ttl: 30, requirePlan: process.env.SUREBET_REQUIRE_PLAN === '1'});
// Miestny zákaz prežije reštart: stránku, ktorú sme videli odmietnutú, nezbiera, kým ju brána neuvidí.
const DENY = createDenialStore({file: path.join(DATA, 'denied.json'), now});
// Stránky, ktoré brána zakázala (plan.disabled, napr. po 403 alebo overovacej stránke): automat ich nechá tak a nič nežiada.
// Počas ukončovania programu platí zákaz pre všetko – žiadna nová navigácia.
let shuttingDown = false;
// Zdroj, na ktorého karte sa objavila normálna HTTP požiadavka z kontextu, ktorý nevieme admittovať (service
// worker): chýba dôkaz, že každá požiadavka ide cez rozpočet. Do reštartu programu sa taký zdroj nezbiera –
// rovnaké fail-closed pravidlo ako pri zákaze, ale dôvod je technický (resource-ledger.mjs `incomplete`).
const UNCONTROLLED = new Set();
// Zákaz zdroja: ukončenie programu, plán brány, miestny zákaz, a konečne rozpočtové povolenie. V central režime
// rozhoduje výhradne centrálna konfigurácia (enabled + efektívny strop; zdroj bez položky nemá schválenú trasu).
// V legacy režime platia ploché kľúče config.json ako doteraz (rateDisabled). Zmena centrálneho súboru
// reštartuje program (SELF), preto stačí hodnoty zo štartu; Stake má navyše vlastný runtime hlídač (stakeAccess).
const off = site => shuttingDown || UNCONTROLLED.has(site) || GATE.off(site) || DENY.has(site) || (site !== 'bet365' &&
  (cfg.central ? centralBlocked(cfg.central, site) : rateDisabled(cfg.raw, site === 'doxxbet' ? 'doxx' : site)));
// Konfigurácia kolektora zdroja: centrálne efektívne stropy premietnuté do plochých kľúčov AdaptiveRate
// (browser-budget.mjs); nike navyše dostáva vyhodnotenú centrálnu položku (jej konštruktor ju číta priamo).
function siteCfg(site) {
  const flat = centralRateCfg(cfg.central, site, cfg.raw);
  // Centrálna položka zdroja ide kolektoru spolu s plochými kľúčmi – autoritatívny hardLimit regulátora
  // sa odvodzuje z overenej centrály (nie z operátorského stropu, ten môže len znížiť).
  const entry = cfg.central && (cfg.central[site] || (site === 'doxx' ? cfg.central.doxxbet : null));
  return entry ? {...flat, bookmakers_central: entry} : flat;
}
// Koniec epizódy kvôli neúplnému účtovníctvu: zdroj sa do reštartu nezbiera (off() cez UNCONTROLLED), aby
// nekontrolované HTTP neobišlo rozpočet. Hláška raz za proces; karta sa zavrie volajúcim cez `lost()`.
const accountingTold = new Set();
function stopSite(key, label, reason) {
  UNCONTROLLED.add(key);
  if (!accountingTold.has(key)) {
    accountingTold.add(key);
    say(`${label}: ${reason} – zdroj do reštartu nezbieram.`);
  }
}
function accountingStop(key, label, ledger, report = upload) {
  if (!ledger || !ledger.incomplete) return false;
  stopSite(key, label, `sieťové účtovníctvo nie je úplné (${ledger.incomplete}); nekontrolované HTTP by obchádzalo rozpočet zdroja`);
  // Odmietnutie už na hlavnom dokumente (presmerovanie na údržbu/prihlásenie alebo 401/403/407/429) je
  // prístupové odmietnutie zdroja – hlási sa bráne rovnakou cestou ako API odmietnutie kolektora,
  // nie iba neúplnosť účtovníctva. Prevzaté súhlasy: redirect/denied vyžaduje obnovu operátorom.
  const m = /^main_document_status:(challenge|\d+)(?::(\d+))?$/.exec(ledger.incomplete);
  if (m) {
    // Retry-After z odpovede dokumentu sa zachováva (dlhšia pauza platí); inak štandardných 30 min.
    const status = m[1] === 'challenge' ? 'challenge' : Number(m[1]);
    const retry = Number(m[2]) || 0;
    const origin = (ORIGINS[key] || '').replace(/\/$/, '');
    if (origin) report({url: origin + '/__surebet_blocked', body: null,
      data: {status: typeof status === 'number' && status >= 300 && status < 400 ? 'redirect' : status,
        ...(key === 'synottip' && status === 401 && {operation: 'main_document'}),
        until: (now() + Math.max(1800, retry)) * 1000}});
  }
  return true;
}
async function checkLanding(tab, ledger) {
  if (!ledger.incomplete && !ledger.documentOK) ledger.fail('unconfirmed_main_document');
  if (ledger.incomplete) throw new Error(ledger.incomplete);
  const gate = await tab.evaluateAsync(`Boolean(
    /^(just a moment|access denied|attention required|verify you are human|sign in|log in|prihlásenie)/i.test(document.title)
    || document.querySelector('#challenge-form,#cf-challenge-running,iframe[src*="challenges.cloudflare.com"],iframe[src*="/recaptcha/"]')
  )`, 5000);
  if (gate !== false) { ledger.fail('main_document_status:challenge'); throw new Error(ledger.incomplete); }
}
// Zavretie vlastného targetu s overením. Intercept (CDP reláciu) smieme odpojiť LEN keď target preukázateľne
// zmizol; pri neistote reláciu necháme na živej karte a zdroj zastavíme (off), inak by stránka posielala HTTP bez Fetch.
// Zavretie vlastnej karty s POTVRDENÍM zániku targetu; vráti true len vtedy. Len po preukázanom zániku
// sa odpája aj browserSession izolovaného kontextu (tým sa kontext disposeOnDetach zahodí); predtým ju
// držíme otvorenú, aby kontext nezostal bez dohľadu a nedal sa znovu zatvoriť.
async function closeOwnTarget(tab) {
  if (!tab || !tab.targetId) return true;
  let gone = false;
  for (let i = 0; i < 3; i++) {
    await closeTab(cfg.base, tab.targetId).catch(() => {});
    try {
      const open = await listTabs(cfg.base);
      if (!open.some(t => t.id === tab.targetId)) { gone = true; break; }
    } catch (_) { return false; }              // nevieme overiť = nezaručené zastavenie
    await sleep(250);
  }
  if (gone) {
    try { tab.browserSession && tab.browserSession.close(); tab.browserSession = null; } catch (_) {}
  }
  return gone;
}
const altStat = {fails: 0};      // spoločná pamäť všetkých kariet: darí sa otvárať alternatívne čiary ázijského handicapu?
const stats = {done: 0, skipped: 0, verifies: 0, lists_done: 0, last_page_at: 0, lastSkip: '', lanes: {}, stop: '', connected: false};

// Predvolený limit požiadavky je 15 s, ale volajúci môže poslať vlastný `signal` (hlásenie blokácie musí skončiť
// do konca ukončenia programu) – nesmie sa prepísať, platí skorší z oboch (`AbortSignal.any`).
async function api(pathname, init = {}) {
  const {signal, ...rest} = init;
  const limit = AbortSignal.timeout(15000);
  return fetch(cfg.server + pathname, {...rest, headers: {'X-Ingest-Token': cfg.token, ...(cfg.name ? {'X-Surebet-Automat': cfg.name} : {}), ...(init.headers || {})}, signal: signal ? AbortSignal.any([signal, limit]) : limit});
}
// Izolované per-bookmaker fronty odosielania (queue.mjs): každá stávkovka má vlastný nezávislý FIFO + prioritný
// C4 receipt pruh, vlastný async gzip flusher, bajtový/položkový strop a hlavičku X-Surebet-Site.
// Globálny strop RAM (`globalQueueBudget`) orezáva len previnilcov nad chránenou podlahou `minSiteBytes`.
// Interný prenos na bránu sa pripíše stránke položky (podiel gzip tela podľa veľkosti JSON položky).
const {globalMaxBytes: QUEUE_GLOBAL_BYTES, minSiteBytes: QUEUE_MIN_SITE_BYTES} = globalQueueBudget(cfg.raw);
const router = createSiteQueueRouter({
  api, now, say,
  isStopped: () => shuttingDown,
  siteOf: item => markerSite(item && item.url, item && item.via) || 'other',
  budgetFor: site => siteQueueBudget(site, cfg.raw),
  globalMaxBytes: QUEUE_GLOBAL_BYTES,
  minSiteBytes: QUEUE_MIN_SITE_BYTES,
  asyncGzip: true,
  sent: (items, sizeOf, wire, ok) => {
    const total = items.reduce((n, i) => n + sizeOf(i), 0) || 1;
    for (const i of items) {
      const m = METERS.get(markerSite(i.url, i.via));
      if (m && (m.generation === undefined || m.generation === i.generation)) m.internal(ok ? 1 : 0, ok ? sizeOf(i) : 0, wire * sizeOf(i) / total);
    }
  },
});
// Meranie prenosu vlastných kariet (traffic.mjs): jedno počítadlo na stránku, prežije výmenu karty, nový proces = nová epocha.
const METERS = new Map();
const ORIGINS = {bet365: 'https://www.bet365.com', nike: NIKE_ORIGIN, doxxbet: DOXX_ORIGIN, fortuna: FORTUNA_ORIGIN, tipsport: TIPSPORT_ORIGIN,
  stake: STAKE_ORIGIN, tipos: TIPOS_SITES.tipos.origin, synottip: TIPOS_SITES.synottip.origin, chance: CHANCE_ORIGIN};
const BET365_TABS = new Set(['fast', 'lists', 'detail3', 'detail4']);
async function metered(name, tab, generation) {
  const site = BET365_TABS.has(name) ? 'bet365' : name;
  if (!METERS.has(site) || METERS.get(site).generation !== generation) {
    METERS.set(site, {...createMeter({site, now}), generation});
  }
  METERS.get(site).attach(tab.s);
  await tab.s.send('Network.enable', NETWORK_PARAMS).catch(() => {});
  return tab;
}
const sendTraffic = () => {
  for (const [site, m] of METERS) if (ORIGINS[site]) {
    if (site === 'nike' && !Number.isSafeInteger(nike.generation)) continue;
    if (site === 'stake' && (stakeLc.phase !== 'running' || stakeLc.lease()?.serverGen !== m.generation)) continue;
    upload({url: ORIGINS[site] + '/__surebet_traffic', body: null, data: m.snapshot(), captured_at: now(),
      ...(site === 'nike' ? {generation: nike.generation} : site === 'stake' ? {generation: m.generation} : {})});
  }
};
const LOG = path.join(DATA, 'visits.log');
function log(e) {
  try { if (fs.statSync(LOG).size > 3e6) fs.renameSync(LOG, LOG + '.1'); } catch (_) {}
  fs.appendFile(LOG, JSON.stringify({at: Math.round(now()), ...e}) + '\n', () => {});
}
// Pauza na prihlásenie: súbor pause.txt s obsahom „1“ (najviac 15 min od zápisu), „0“ = pokračovať.
function paused() {
  try { const f = path.join(DATA, 'pause.txt'); return fs.readFileSync(f, 'utf8').trim() === '1' && Date.now() - fs.statSync(f).mtimeMs < 15 * 60000; } catch (_) { return false; }
}
let dumps = 0;        // dočasná diagnostika: HTML prvých 2 zápasov po štarte (priečinok dumps/)
const dump = () => dumps > 0, dumpDone = () => { dumps--; };
async function dumpWrite(tab, name) {
  const html = await tab.evaluate(`(document.querySelector('[role="main"]') || {}).outerHTML || ''`);
  fs.mkdirSync(path.join(DATA, 'dumps'), {recursive: true});
  fs.writeFileSync(path.join(DATA, 'dumps', name + '.html'), String(html).slice(0, 1500000));
}
let shots = 0;
async function shot(tab, name) {      // dočasná diagnostika: obrázok stránky, ktorú Bet365 neukázal (najviac 12)
  if (shots >= 12) return; shots++;
  const r = await tab.s.send('Page.captureScreenshot', {format: 'jpeg', quality: 50}, 10000);
  fs.mkdirSync(path.join(DATA, 'shots'), {recursive: true});
  fs.writeFileSync(path.join(DATA, 'shots', name + '.jpg'), Buffer.from(r.data, 'base64'));
}
// Záznam na backtest (voliteľné, config.json: "record_sec": 120): raz za record_sec uloží do priečinka record/ posledné odpovede
// vlastných zberačov (to isté, čo ide na server) ako jeden .json.gz – dá sa nimi prehrať kód ľubovoľnej vetvy bez zmeny servera.
// Sám sa vypne po record_minutes (predvolene 45) a drží najviac 40 súborov. Na zber ani na odosielanie nemá vplyv.
const REC = {sec: Math.max(0, Number(cfg.raw.record_sec) || 0), until: now() + 60 * Math.min(240, Number(cfg.raw.record_minutes) || 45), last: new Map()};
const recKeep = item => { if (REC.sec && now() < REC.until && item && item.data && !/__surebet_/.test(item.url || '')) REC.last.set(item.url + '|' + JSON.stringify(item.body ?? null), {url: item.url, body: item.body ?? null, data: item.data, ts: item.captured_at || now()}); };
function recDump() {
  if (!REC.sec || now() >= REC.until || !REC.last.size) return;
  try {
    const t = now(), dir = path.join(DATA, 'record');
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
// Hlásenia blokácie majú vlastnú cestu s potvrdením (plan.mjs): vo fronte s kurzami sa ich prijatie nedozvie.
// Zároveň zakladajú miestny zákaz, aby sa stránka nezbierala ani po reštarte.
const POSTER = createMarkerPoster({api, now, say, onok: item => { const s = markerSite(item.url, item.via); if (s) DENY.confirm(s); }});
const wantReceipt = opts => opts === true || (opts !== null && typeof opts === 'object' && opts.waitForReceipt === true);
const upload = async (item, opts = false) => {
  const url = String(item.url || '');
  if (!url.endsWith('/__surebet_blocked')) {
    recKeep(item);
    if (wantReceipt(opts)) return router.receipt(item);
    router.enqueue(item);
    return;
  }
  const site = markerSite(item.url, item.via);
  if (site) DENY.ban(site, (item.data || {}).status, item.url, item.via, item.generation);
  // Starý panel nepotvrdzuje prevzatie zákazu; miestny zákaz sa preto v tomto režime sám neuvoľní.
  if (!GATE.gateway()) {
    if (!item.via) router.enqueue(item);
    return;
  }
  POSTER.post(item);       // doručuje sa na pozadí (opakovanie + potvrdenie); zberač na bránu nečaká
};

// Keď brána hlásenie prijala a postavila po tom nový plán, miestny zákaz sa zruší – ďalej ho vedie brána.
const settleDeny = () => { if (GATE.gateway()) for (const s of DENY.settle(Number(plan.at) || 0)) say('Miestny zákaz ' + s + ' zrušený – rozhoduje plán brány.'); };

// Ukončenie programu (systemd SIGTERM/SIGINT, stop.txt, samoobnova): najprv prestať otvárať stránky a potom ešte
// chvíľu doručovať hlásenia blokácie – inak by z fronty zmizli pri reštarte a brána by o zákaze nevedela.
let ending = null;
// Háčiky ukončenia (napr. zavretie vlastnej karty Stake): bežia pred doručením hlásení blokácie,
// každý s vlastným stropom – zlyhanie jedného nezablokuje skon programu.
const SHUTDOWN_HOOKS = [];
function shutdown(why, code = 0) {
  if (ending) return ending;
  shuttingDown = true;
  say(why + ' – doručujem čakajúce hlásenia blokácie…');
  const timeout = Symbol();
  ending = Promise.all([closeStoppedTabs, ...SHUTDOWN_HOOKS].map(async fn => {
    try { return await Promise.race([fn(), sleep(6000).then(() => timeout)]) !== timeout; }
    catch (_) { return false; }
  })).then(async results => {
    const ok = results.every(Boolean);
    await POSTER.flush(20).catch(() => {});
    say(ok ? 'Ukončené.' : 'STOP neúplný: zatvorenie vlastných zdrojov sa nepotvrdilo.');
    process.exit(ok ? code : 1);
  });
  return ending;
}
for (const sig of ['SIGINT', 'SIGTERM']) process.on(sig, () => shutdown('Ukončujem (' + sig + ')'));
// Blokácie, ktoré vidí rozšírenie: receiver /status hlási ukončené karty so stavom `blocked`. Zákaz sa zapíše
// miestne (prežije reštart) a nahlási bráne; nedostupný receiver = žiadna informácia, zber pokračuje.
const RECEIVER = String(process.env.SUREBET_BET365_RECEIVER || '').replace(/\/$/, '');
const SEEN_FILE = path.join(DATA, 'bet365-blocked.json');
const SEEN = (() => { try { return JSON.parse(fs.readFileSync(SEEN_FILE, 'utf8')) || {}; } catch (_) { return {}; } })();
let receiverTold = false, receiverBusy = false;
async function pollReceiver() {
  // Miestny zákaz sa dá zrušiť len plánom brány – v režime starého panela by pollReceiver vytvoril zákaz,
  // ktorý by nikdy nezmizol. Preto sa stav receivera používa iba v režime brány.
  if (!RECEIVER || shuttingDown || receiverBusy || !GATE.gateway()) return;
  receiverBusy = true;
  try {
    const r = await fetch(RECEIVER + '/status', {signal: AbortSignal.timeout(5000)});
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const blocks = receiverBlocks(await r.json(), now(), SEEN);
    for (const b of blocks) {
      SEEN[b.tab] = b.at;
      try { fs.writeFileSync(SEEN_FILE + '.tmp', JSON.stringify(SEEN)); fs.renameSync(SEEN_FILE + '.tmp', SEEN_FILE); } catch (_) {}
      DENY.ban('bet365', 'challenge');       // `off()` tým zastaví karty; zákaz drží, kým ho brána neprevezme
      say('Bet365: rozšírenie hlási blokáciu (karta ' + b.tab + ') – Bet365 zastavený, hlásim bráne.');
      upload({url: 'https://www.bet365.com/__surebet_blocked', body: null, data: {status: 'challenge'}});   // doručuje sa na pozadí
    }
    receiverTold = false;
  } catch (e) { if (!receiverTold) { receiverTold = true; say('Receiver Bet365 neodpovedá (' + (e.message || e) + ') – zber pokračuje bez jeho stavu.'); } }
  finally { receiverBusy = false; }
}

let replayedDenials = false, planBusy = false;
async function loadPlan() {
  if (planBusy) return false;
  planBusy = true;
  let ok = false;
  try {
    const r = await api('/api/ingest-wanted?source=cdp');
    if (r.ok) {
      let body = null;
      try { body = JSON.parse(await r.text()); } catch (_) {}
      if (body && GATE.apply(body)) {
        plan = body;
        if (!replayedDenials && GATE.gateway()) {
          replayedDenials = true;
          for (const b of DENY.unsent()) if (b.url)
            POSTER.post({url: b.url, body: null, data: {status: b.status}, ...(b.via ? {via: b.via} : {}),
              ...(b.generation !== undefined ? {generation: b.generation} : {})});
        }
        settleDeny(); POSTER.kick(); ok = true;
      }
    }
  } catch (_) {}
  finally { planBusy = false; }
  // Brána bez čerstvého plánu: zákaz pre všetky zberače. Ich `planOff` vidí len posledný plán – bez tohto by
  // starý plán ticho povoľoval zber stránok, ktoré brána medzitým mohla zakázať. Panelový režim sa nemení.
  if (!ok && GATE.gateway() && !GATE.ready()) plan = {...plan, disabled: [...new Set([...(Array.isArray(plan.disabled) ? plan.disabled : []), ...cfg.sites, 'bet365'])]};
  void closeStoppedTabs();                        // zákaz zastaví aj natívne požiadavky otvorenej stránky
  return ok;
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
    const u = router.summary();
    await api('/api/extension-heartbeat', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({
      source: 'cdp', version: VERSION, collect: true, queue: u.queue, upload_last: u.last, upload_errors: u.errors,
      upload_error: u.error, runner: runnerState(planner)})});
  } catch (_) {}
}

// Vlastné karty: ich čísla si pamätáme v state.json, aby po reštarte programu nepribúdali nové. Cudzích kariet sa nedotýkame.
const STATE = process.env.SUREBET_STATE || path.join(DATA, 'state.json');
// Jediná cesta zápisu state.json: tmp + fsync + rename + fsync adresára – záznam vlastníctva kariet ani
// záznam epizódy Stake sa pri páde procesu/hosta nestratí a nerozbije (atómový aj trvalý zápis).
function writeStateFile(st) {
  const tmp = STATE + '.tmp';
  const fd = fs.openSync(tmp, 'w', 0o600);
  try {
    fs.writeSync(fd, JSON.stringify(st));
    fs.fsyncSync(fd);
  } finally { fs.closeSync(fd); }
  fs.renameSync(tmp, STATE);
  try {
    const dfd = fs.openSync(path.dirname(STATE), 'r');
    try { fs.fsyncSync(dfd); } finally { fs.closeSync(dfd); }
  } catch (_) {}
}
// Oddelené zámky (R20 Objective 1):
//  - `stateLock`: krátky atómový read-modify-write pre state.json (nikdy sa nedrží počas sieťových/CDP čakaní),
//  - `siteTabLocks`: per-site zámok otvárania/recyklácie kariet, aby pomalá karta jednej stávkovky (napr.
//    SYNOTtip/Tipsport) neblokovala otvorenie karty Niké ani CAS zápisy epizódy Stake.
let stateLock = Promise.resolve();
function withStateLock(fn) { const p = stateLock.then(fn); stateLock = p.catch(() => {}); return p; }
const siteTabLocks = new Map();
function siteTabLocked(site, fn) {
  const key = String(site || 'other').toLowerCase();
  const prev = siteTabLocks.get(key) || Promise.resolve();
  const p = prev.then(fn);
  const next = p.catch(() => {});
  siteTabLocks.set(key, next);
  next.finally(() => { if (siteTabLocks.get(key) === next) siteTabLocks.delete(key); });
  return p;
}
function readStateSafe() {
  try { return JSON.parse(fs.readFileSync(STATE, 'utf8')) || {}; } catch (_) { return {}; }
}
// Sieťový permit (network pacing zdrojov s rozpočtom) sa pripája karte pri jej vytvorení — intercept musí
// byť aktívny ešte pred prvou navigáciou, inak by úvodný nápor požiadaviek stránky obišiel rozpočet.
const ownTab = (name, permit = null, ledger = null, origin = null, generation = undefined) =>
  siteTabLocked(siteKeyForTab(name), () => ownTabRaw(name, permit, ledger, origin, generation));
const recycleTab = (name, old) => siteTabLocked(siteKeyForTab(name), () => recycleTabRaw(name, old));
function siteKeyForTab(name) {
  return ['fast', 'lists', 'detail3', 'detail4'].includes(name) ? 'bet365' : String(name || '').toLowerCase();
}
// Sledovanie vlastných targetov je vždy (nielen central): zakázaná stránka nesmie nechať otvorenú kartu s
// natívnym pozadím – prejavilo by sa to ako obchádzanie rozpočtu/zákazu. Bet365 karty (fast/lists/detail*)
// zoznam nezatvára – tie drží ich vlastná slučka a plánovací zákaz zastavuje len návštevy.
let ownedTargets = {};
try { ownedTargets = JSON.parse(fs.readFileSync(STATE, 'utf8'))?.tabs || {}; } catch (_) {}
const closingTargets = new Set();
async function closeStoppedTabs() {
  await Promise.all(Object.entries(ownedTargets).map(async ([name, id]) => {
    const site = siteKeyForTab(name);
    if (site === 'bet365') return;
    if (!id || closingTargets.has(id) || (cfg.sites.includes(site) && !off(site))) return;
    closingTargets.add(id);
    try {
      await closeTab(cfg.base, id);
      if (ownedTargets[name] === id) delete ownedTargets[name];
    } catch (_) {
      // Lokálne CDP môže byť pri štarte nedostupné; ďalší plán skúsi zavretie znova.
    } finally { closingTargets.delete(id); }
  }));
}
async function ownTabRaw(name, permit = null, ledger = null, origin = null, generation = undefined) {
  const st = readStateSafe();
  const key = siteKeyForTab(name);
  const proxySpec = resolveSiteProxy(key);
  if (name === 'tipsport') assertTipsportRoute(proxySpec, process.env.SUREBET_PROXIES_FILE);
  if (proxySpec.enabled && proxySpec.error) {
    throw new Error(`Proxy fail-closed (${proxySpec.bookmaker}): ${proxySpec.error}`);
  }
  // Pri izolovanom kontexte sú skripty stránky VŠETKY zakázané (Tab.prepare): žiadne natívne pozadie,
  // žiadni workeri ani WebSockety – kolektorova API volania robí cez Runtime.evaluate, ktoré zákaz
  // skriptov nezastavuje. Bet365 lanes (login profil) ostávajú so skriptami ako doteraz.
  const scripts = !BUDGET_SITES.has(key);
  // Sieťovo kontrolované zdroje zbierame vždy v IZOLOVANOM BrowserContexte: rozpočtový intercept vyradí
  // všetko zdieľané (úložisko, servisné workery, cache) aj cudzie ciele používateľovho profilu z hranice
  // kontroly. Fail-closed: bez izolovaného kontextu sa karta neotvorí (žiadny fallback na zdieľaný profil).
  const isolate = BUDGET_SITES.has(key);
  const tabs = await listTabs(cfg.base);
  const savedRoute = (st.routes || {})[name] || 'direct';
  // Izolované karty sa po reštarte procesu nepoužijú znova (patria browserSession starého procesu) –
  // uložený id je vždy nová karta, zvyšok uprace closeStoppedTabs/počasie ako doteraz.
  let t = !isolate && savedRoute === proxySpec.effectiveRoute ? tabs.find(x => x.id === (st.tabs || {})[name]) : null;
  let staleId = (st.tabs || {})[name];
  if (!t) {
    t = await newWindowTab(cfg.base, false, proxySpec, {isolate});
    await withStateLock(() => {
      const cur = readStateSafe();
      staleId = (cur.tabs || {})[name] || staleId;
      cur.tabs = {...(cur.tabs || {}), [name]: t.id};
      cur.routes = {...(cur.routes || {}), [name]: proxySpec.effectiveRoute};
      writeStateFile(cur);
    });
    // Karta na zastaralej trase (zmena proxy) alebo mimo zoznamu sa nesmie nechať visieť: jej natívne pozadie
    // by bežalo bez interceptu a mimo rozpočet/zákaz, navyše na trase, ktorá už neplatí (fail-closed proxy).
    // closeStoppedTabs ju zavrie pri najbližšom pláne a skúša znova, kým sa nepotvrdí (umelý kľúč nikdy
    // nie je „povolená“). Po reštarte procesu sa umelé kľúče strácajú – záznam v state.json ukazuje na novú
    // kartu; tieto hraničné zvyšky zostávajú na manuálnom uprataní ako doteraz.
    if (staleId && staleId !== t.id) ownedTargets['stale-' + staleId] = staleId;
  }
  ownedTargets[name] = t.id;
  let tab = null;
  try {
    tab = new Tab(await new Session(t.webSocketDebuggerUrl).open());
    tab.targetId = t.id;
    tab.browserSession = t.browserSession;
    // Poradie pred prvou navigáciou: najprv zákaz skriptov (Tab.prepare), potom intercept a účtovníctvo.
    // Bez potvrdeného ledgera karta zdroj nezberie – pri zakázaných skriptoch nič zo stránky nevznikne
    // samo a brána typov pri intercepte pustí len navigáciu hlavného rámca a API volania kolektora.
    await tab.prepare({scripts});
    // gate pri intercepci pred povolením (bez minutia rozpočtu): (1) typ je potrebný pre zber – navigácia
    // hlavného rámcu alebo XHR/Fetch kolektora (browser-budget.mjs admitType; mainFrameId ledgera sa číta
    // až pri požiadavke, po attach), (2) cieľ patria sieti zdroja – žiadne tretie strany cez náš rozpočet.
    const netOrigin = origin || '';
    const gate = params => {
      try {
        if (!admitType(params, ledger && ledger.mainFrameId)) return false;
        const u = params && params.request && params.request.url || '';
        return !netOrigin || !/^https?:/i.test(u) || new URL(u).origin === netOrigin;
      } catch (_) { return false; }
    };
    await attachProxyAuth(tab.s, proxySpec, permit, gate);
    // Účtovníctvo kontextov sa pripája pred prvou navigáciou; bez potvrdenia úplnosti kartu zavrieme a zdroj
    // nezberáme (inak by pozadie/workery mohli posielať HTTP mimo rozpočtu alebo by sa meralo neúplne).
    if (ledger) {
      await ledger.attach(tab.s, {permit, origin});
      if (!ledger.ready) {
        throw new Error('net-accounting-incomplete:' + (ledger.incomplete || 'not_ready'));
      }
    }
    return await metered(name, tab, generation);
  } catch (err) {
    // Pri každej chybe nastavenia (Session.open, prepare, attachProxyAuth, ledger) zavri target aj
    // browserSession izolovaného kontextu až po potvrdenom zániku karty; inak kartu zablokuj fail-closed.
    const handle = tab || {targetId: t.id, browserSession: t.browserSession};
    if (await closeOwnTarget(handle)) {
      try { tab && tab.s && tab.s.close(); } catch (_) {}
      if (ownedTargets[name] === t.id) delete ownedTargets[name];
    } else {
      stopSite(siteKeyForTab(name), name, 'kartu sa nepodarilo potvrdene zavrieť; intercept ostáva na živej karte');
    }
    throw err;
  }
}
// Výmena karty za novú (uvoľnenie pamäte): najprv nové okno na pozadí, až potom sa staré zatvorí – Chrome nikdy neostane
// bez okna automatu. Prihlásenie ostáva (rovnaký profil), proxy kontext ostáva izolovaný pre stávkovku.
async function recycleTabRaw(name, old) {
  const proxySpec = resolveSiteProxy(siteKeyForTab(name));
  if (name === 'tipsport') assertTipsportRoute(proxySpec, process.env.SUREBET_PROXIES_FILE);
  if (proxySpec.enabled && proxySpec.error) {
    throw new Error(`Proxy fail-closed (${proxySpec.bookmaker}): ${proxySpec.error}`);
  }
  const t = await newWindowTab(cfg.base, true, proxySpec);
  const tab = new Tab(await new Session(t.webSocketDebuggerUrl).open());
  await tab.prepare();
  await attachProxyAuth(tab.s, proxySpec);
  await metered(name, tab);
  let oldId = null;
  await withStateLock(() => {
    const cur = readStateSafe();
    oldId = (cur.tabs || {})[name];
    cur.tabs = {...(cur.tabs || {}), [name]: t.id};
    cur.routes = {...(cur.routes || {}), [name]: proxySpec.effectiveRoute};
    writeStateFile(cur);
  });
  ownedTargets[name] = t.id;            // sledovanie musí ísť za vymenovanou kartou, inak by zákaz nedokázal novú zavrieť
  tab.targetId = t.id;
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
    stopped: () => stop || !!stats.stop || off('bet365'),
    // Zákaz zo strany plánu/zákazu nie je blokácia stránky: nezastavuje program natrvalo, len kartu – po obnovení
    // povolenia sa pokračuje (kontrola na začiatku slučky). Skutočná blokácia stránky zastaví program ako doteraz.
    // Skutočná blokácia sa zapíše (miestny zákaz) a zaradí bráne hneď, nie až po skončení všetkých kariet: tie môžu
    // ešte čakať na CDP a SIGTERM by inak prišiel skôr – `flush(20)` by našiel prázdnu frontu a zákaz by sa stratil.
    // Duplicitu určuje len už zaznamenaná blokácia (`stats.stop`), nie `off()`: výzva zistená po vypršaní plánu
    // alebo počas ukončovania sa musí zapísať, inak by čerstvý plán zber obnovil bez `resume`.
    stopAll: reason => {
      if (stats.stop) return;
      stats.stop = reason;
      if (GATE.gateway()) upload({url: 'https://www.bet365.com/__surebet_blocked', body: null, data: {status: 'challenge'}, captured_at: Math.round(now())});
    },
    // Zakázaná/ukončovaná stránka sa nesmie ani otvoriť: návšteva skončí ako `denied` (karta stojí, nič sa nehlási).
    denied: () => off('bet365')});
  const results = await Promise.all(names.map(n => lane(n).catch(() => 'closed').finally(() => { stop = true; })));
  for (const t of Object.values(tabs)) t.s.close();
  stats.connected = false;
  return results;
}

function collectorState(key, requireExisting = false) {
  const file = path.join(DATA, key + '-state.json');
  let state = {};
  try {
    const saved = JSON.parse(fs.readFileSync(file, 'utf8'));
    if (requireExisting && (!saved || typeof saved !== 'object' || Array.isArray(saved))) throw Error('Neplatný stav zdroja');
    state = saved || {};
  } catch (e) { if (requireExisting) throw e; }
  const load = () => state;
  const save = patch => {
    state = {...state, ...patch};
    try {
      fs.writeFileSync(file + '.tmp', JSON.stringify(state), {mode: 0o600});
      fs.renameSync(file + '.tmp', file);
    } catch (e) { say(`${key}: stav tempa sa nepodarilo uložiť (${e.code || 'IO'}).`); }
  };
  const paused = () => now() < Math.max(Number(state.blockedUntil) || 0, Number(state.adaptive_rate?.backoff) || 0);
  return {load, save, paused};
}

// --- Niké, Fortuna, DOXXbet: vlastná karta na stránke stávkovky, požiadavky vykonáva stránka, plánuje ich tento
// program (nike.mjs, fortuna.mjs, doxx.mjs). Sieťový rozpočet (browser-budget.mjs): kolektor sa vytvorí ešte pred
// kartou, pretože jeho AdaptiveRate admittuje cez permit VŠETKY požiadavky karty od prvej navigácie – natívne
// pozadie stránky tak nemá žiadnu nechránenú medzeru. Kolektor musí networkPaced potvrdiť, inak sa karta neotvorí
// (bez potvrdenia by čakal dvakrát: sám aj cez permit). Na konci epizódy sa karta zavrie – zatvorená stránka
// neposiela nič, preto medzi epizódami nikdy nebeží pozadie bez interceptu.
const nike = {collector: null, connected: false}, fortuna = {collector: null, connected: false}, doxx = {collector: null, connected: false},
  chance = {collector: null, connected: false};
// Číslo prideľuje brána pred prvou navigáciou. Oneskorený upload nesmie prevziať číslo novej karty.
async function claimNikeEpisode({previous, claim}) {
  const response = await api('/api/ingest-nike-generation', {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify({previous, claim})});
  if (!response.ok) throw new Error(`Niké: registrácia generácie (HTTP ${response.status})`);
  const {generation} = await response.json();
  if (!Number.isSafeInteger(generation) || generation !== previous + 1) throw new Error('Niké: neplatná generácia brány');
  return generation;
}
async function siteLoop(box, key, label, home, Collector, evalTimeout = 35000) {
  const d = {now, sleep, upload, plan: () => plan, say, cfg: siteCfg(key), off: () => off(key), api, networkPaced: true, ...collectorState(key)};
  const isNike = key === 'nike';
  let ownedGeneration = null, pendingClaim = null;
  for (;;) {
    // Po pozorovanom vypnutí alebo rýchlom operátorskom disable+enable / sites resume (neudelená vyššia
    // generácia) smie nová, výslovne povolená epizóda prevziať nový plán; cudziu udelenú epizódu nekradneme.
    const nikePlanned = isNike && GATE.ready() ? plan.generation?.nike : null;
    const nikeClaimed = !GATE.ready() || plan.generation_claimed?.nike !== false;
    if (isNike && GATE.ready() && (
        plan.disabled?.includes(key) ||
        (!nikeClaimed && Number.isSafeInteger(nikePlanned) && (
          (ownedGeneration !== null && nikePlanned > ownedGeneration) ||
          (pendingClaim && nikePlanned > pendingClaim.previous)
        )))) {
      ownedGeneration = pendingClaim = null;
    }
    if (off(key) || d.paused()) { await sleep(5000); continue; }
    if (!await coopReady(key)) { await sleep(500); continue; }
    let tab = null, col = null, ledger = null;
    let report = upload, generation;
    try {
      await version(cfg.base);
      if (isNike) {
        const planned = GATE.ready() && plan.generation?.nike;
        if (!Number.isSafeInteger(planned) || planned < 0 ||
            (!pendingClaim && ownedGeneration !== null && planned !== ownedGeneration) ||
            (pendingClaim && planned > pendingClaim.previous + 1)) {
          await sleep(1000);
          continue;
        }
        // Pri neznámom výsledku opakuj tú istú registráciu; nikdy si neprivlastni novšieho producenta.
        pendingClaim ??= {previous: planned, claim: randomUUID()};
        generation = await claimNikeEpisode(pendingClaim);
        pendingClaim = null;
        ownedGeneration = box.generation = generation;
        report = (item, opts) => upload({...item, captured_at: item.captured_at ?? now(), generation}, opts);
        await report({url: NIKE_ORIGIN + '/__surebet_state', data: {nike_lifecycle: 'reconnecting'}});
      }
      ledger = new ResourceLedger();
      col = new Collector({...d, ...(isNike ? {generation, uploadQueue: router.get(key)} : {}),
        upload: report, evalAsync: e => ledger.evaluate(tab, e, evalTimeout)});
      if (!networkPacedConfirmed(col)) {
        if (!box.toldPaced) {
          box.toldPaced = true;
          say(label + ': kolektor nepotvrdil networkPaced – kartu neotváram (pozadie stránky by obchádzalo rozpočet alebo by sa tempo počítalo dvakrát). Nasadená verzia kolektora je stará.');
        }
        continue;
      }
      const lost = () => off(key) || (isNike
        ? col.blockedUntil > now() || plan.generation?.nike > generation
        : d.paused()) || col.disposed || !tab || tab.closed || !!ledger.incomplete;
      tab = await ownTab(key, createBudgetPermit({col, lost, ledger, site: key}), ledger, new URL(home).origin, generation);
      // zákaz prišiel počas otvárania karty: navigate ho overí tesne pred adresou, nič neotvárať
      if (await tab.navigate(home, () => off(key) || d.paused()) === false) continue;
      if (coopBootRefused(col, ledger)) { await sleep(500); continue; }
      if (key === 'chance') {
        try {
          if (!await waitOfferSessionReady(tab, ledger, {origin: CHANCE_ORIGIN, stop: () => off(key) || d.paused()})) continue;
        } catch {
          // Nespúšťať REST ani slučku nových navigácií s nepotvrdenou reláciou.
          if (!accountingStop(key, label, ledger, report)) stopSite(key, label, 'nepotvrdená relácia');
          continue;
        }
      } else {
        await checkLanding(tab, ledger);
      }
      wireTransportTiming({session: tab.s, col});      // kauzálne časovanie transportu cez CDP (merací režim tempa)
      box.collector = col; box.connected = true; box.ledger = ledger;
      say(label + ': karta pripravená, zber beží (tempo najviac ' + col.rate.toFixed(1) + '/s, zoznamy každých ' + col.roundSec + ' s).');
      const why = await col.run(lost);
      if (!accountingStop(key, label, ledger, report)) {
        if (isNike && !off(key) && col.blockedUntil <= now() && plan.generation?.nike <= generation) {
          say(`${label}: strata karty/relácie (${why === 'page' ? 'page' : 'target'}), generácia ${generation}`);
          await report({url: NIKE_ORIGIN + '/__surebet_state', data: {nike_lifecycle: 'lost'}});
        } else if (!isNike) say(label + (why === 'page' ? ': stránka neodpovedá – otváram ju znova.' : ': karta bola zatvorená – otvorím novú.'));
      }
    } catch (e) {
      accountingStop(key, label, ledger, report);
      if (coopBootRefused(col, ledger)) { await sleep(500); continue; }
      if (box.connected) say(label + ': spojenie s Chrome sa prerušilo (' + (e.message || e) + ') – skúšam znova.');
      else if (!box.told) { box.told = true; say(label + ': kartu sa nepodarilo pripraviť (' + (e.message || e) + ') – skúšam znova každých 5 s.'); }
      if (isNike && generation !== undefined && !off(key) && !ledger?.incomplete)
        await report({url: NIKE_ORIGIN + '/__surebet_state', data: {nike_lifecycle: 'lost'}});
    } finally {
      box.connected = false; box.collector = null; box.budgetSample = null; box.ledger = null;
      if (isNike) box.generation = null;
      if (col) col.disposed = true;
      // Intercept sa odpojí len po preukázanom zániku targetu; inak relácia ostane na živej karte a zdroj
      // sa zastaví (fail closed), aby stránka neposielala HTTP bez Fetch.
      const gone = await closeOwnTarget(tab);
      if (gone) {
        try { ledger && ledger.detach(); } catch (_) {}
        try { tab && tab.s.close(); } catch (_) {}
      } else if (tab && tab.targetId) {
        stopSite(key, label, 'kartu sa nepodarilo potvrdene zavrieť; intercept ostáva na živej karte');
      }
    }
    await sleep(5000);
  }
}

// Tipsport PREMATCH: vlastná izolovaná karta /kurzy (skripty stránky zakázané) inicializuje serverovú reláciu
// (JSESSIONID); kolektor potom volá REST ponuku fetchom z tejto stránky. Bez relácie API vracia
// 401 SESSION_DOES_NOT_EXIST (príčina pôvodných 401 natívneho anonymného klienta, 6.12.2026).
const tipsport = {collector: null, connected: false};
// Overenie platného cookie relácie Tipsportu (len prítomnosť a platnosť; hodnota sa nikdy neloguje ani nevracia).
function hasValidJsessionCookie(cookies, nowSec = now()) {
  if (!Array.isArray(cookies)) return false;
  return cookies.some(c => {
    if (!c || c.name !== 'JSESSIONID' || typeof c.value !== 'string') return false;
    const val = c.value.trim();
    if (!val || val.toLowerCase() === 'null' || val.toLowerCase() === 'undefined') return false;
    if (typeof c.expires === 'number' && Number.isFinite(c.expires) && c.expires > 0 && c.expires <= nowSec) return false;
    return true;
  });
}
// Po navigácii na /kurzy počká na dokončenie hlavného dokumentu na vlastnom origine,
// overí pristátie bez výzvy (checkLanding), prítomnosť platného cookie JSESSIONID a krátke usadenie serverovej
// relácie pred prvým REST dopytom. Zlyhanie ledgera (401/403/429/302/challenge/unconfirmed) vyhodí okamžite.
async function waitOfferSessionReady(tab, ledger, {
  origin = TIPSPORT_ORIGIN,
  stop = () => false,
  nowFn = now,
  sleepFn = sleep,
  timeoutMs = 5000,
  pollMs = 100,
  settleMs = 500,
} = {}) {
  const started = nowFn();
  let waitedMs = 0;
  const stepMs = Math.max(1, pollMs);
  const expired = () => waitedMs >= timeoutMs || (nowFn() - started) * 1000 >= timeoutMs;
  const checkLedger = (pending = false) => {
    if (!pending && !ledger.incomplete && !ledger.documentOK) ledger.fail('unconfirmed_main_document');
    if (ledger.incomplete) throw new Error(ledger.incomplete);
  };
  const checkTab = () => {
    if (!tab || tab.closed) throw new Error('karta sa zatvorila počas inicializácie');
  };
  let loaded = false;
  for (;;) {
    // Po commite navigácie ešte nemuselo prísť potvrdenie hlavného dokumentu.
    // Chance naň čaká len do deadline; neúplné účtovníctvo končí okamžite.
    checkLedger(origin === CHANCE_ORIGIN && !expired());
    if (stop()) return false;
    checkTab();
    loaded = ledger.documentOK && await tab.evaluateAsync(
      `location.origin === ${JSON.stringify(origin)} && document.readyState === 'complete'`,
      5000,
    ) === true;
    if (loaded || expired()) break;
    await sleepFn(stepMs);
    waitedMs += stepMs;
  }
  checkLedger();
  if (stop()) return false;
  checkTab();
  await checkLanding(tab, ledger);
  if (!loaded) throw new Error('relácia sa neinicializovala (stránka /kurzy sa nedočítala)');
  let hasCookie = false;
  for (;;) {
    checkLedger();
    if (stop()) return false;
    checkTab();
    const {cookies = []} = await tab.s.send('Network.getCookies', {urls: [origin + '/']},
      origin === CHANCE_ORIGIN ? timeoutMs : undefined);
    hasCookie = hasValidJsessionCookie(cookies, nowFn());
    if (hasCookie || expired()) break;
    await sleepFn(stepMs);
    waitedMs += stepMs;
  }
  checkLedger();
  if (stop()) return false;
  checkTab();
  if (!hasCookie) throw new Error('relácia sa neinicializovala (chýba JSESSIONID)');
  let remaining = Math.max(0, settleMs);
  while (remaining > 0) {
    checkLedger();
    if (stop()) return false;
    checkTab();
    const chunk = Math.min(stepMs, remaining);
    await sleepFn(chunk);
    remaining -= chunk;
  }
  checkLedger();
  if (stop()) return false;
  checkTab();
  return true;
}
let verify = {}, verifyBusy = false;
async function loadVerify() {
  if (verifyBusy || shuttingDown) return;
  verifyBusy = true;
  try { const r = await api('/api/ingest-verify'); verify = r.ok ? await r.json() : {}; } catch { verify = {}; }
  finally { verifyBusy = false; }
}
async function tipsportLoop() {
  // Schválená trasa/rozpočet sa berie z tej istej centrálnej konfigurácie ako všetky ostatné zdroje
  // (pri štarte načítaná z env/config cesty – nie druhým načítaním len z env, čo by cestu z config.json prehliadlo).
  const bookConfig = cfg.central && cfg.central.tipsport;
  if (!cfg.central) { say('Tipsport: chýba centrálna konfigurácia; kartu neotváram.'); return; }
  if (bookConfig?.enabled !== true || bookConfig.authoritative_source !== 'bookmakers.json' ||
      !(bookConfig.operator_desired_max_rps > 0 && bookConfig.authorized_max_rps > 0 && bookConfig.effective_ceiling_rps > 0)) {
    say('Tipsport: chýba schválená trasa/rozpočet alebo výslovná aktivácia; kartu neotváram.'); return;
  }
  const d = {now, sleep, upload, plan: () => plan, verify: () => verify, say, cfg: siteCfg('tipsport'), bookConfig,
    ...gatewayVerification(api, (...args) => METERS.get('tipsport')?.internal(...args)),
    off: () => !GATE.gateway() || off('tipsport'), networkPaced: true, ...collectorState('tipsport')};
  setInterval(loadVerify, 500);
  let retries = 0;                                // neúspešné/krátke epizódy za sebou -> rastúca pauza (5 s .. 15 min)
  for (;;) {
    if (d.off() || d.paused()) { await sleep(5000); continue; }
    if (!await coopReady('tipsport')) { await sleep(500); continue; }
    let tab = null, col = null, ledger = null, ready = 0;
    let why, planExpired = false;
    try {
      await version(cfg.base);
      ledger = new ResourceLedger();
      col = new TipsportCollector({...d, evalAsync: e => ledger.evaluate(tab, e, 30000)});
      if (!networkPacedConfirmed(col)) {
        // Trvalý nesúlad nasadenej verzie: bez potvrdeného tempa sa karta neotvára vôbec (žiadna slučka).
        say('Tipsport: kolektor nepotvrdil networkPaced – kartu neotváram (pozadie stránky by obchádzalo rozpočet alebo by sa tempo počítalo dvakrát). Nasadená verzia kolektora je stará.');
        return;
      }
      const lost = () => d.off() || col.disposed || !tab || tab.closed || !!ledger.incomplete;
      tab = await ownTab('tipsport', createBudgetPermit({col, lost, ledger, site: 'tipsport'}), ledger, TIPSPORT_ORIGIN);
      // zákaz/pauza prišli počas otvárania karty: continue len pri d.off()/d.paused() (line 829 potom spí 5 s);
      // neočakávané zatvorenie karty musí vyhodiť výnimku do catch -> exponenciálny backoff tipsportRetries.
      const stopBoot = () => d.off() || d.paused();
      if (await tab.navigate(TIPSPORT_HOME, stopBoot) === false) continue;
      if (coopBootRefused(col, ledger)) { await sleep(500); continue; }
      if (await waitOfferSessionReady(tab, ledger, {stop: stopBoot}) === false) continue;
      wireTransportTiming({session: tab.s, col});      // kauzálne časovanie transportu cez CDP (merací režim tempa)
      ready = now();
      tipsport.collector = col; tipsport.connected = true; tipsport.ledger = ledger;
      say(`Tipsport: relácia pripravená; úvodné tempo ${col.rate.toFixed(2)} req/s, adaptívny strop ${col.hardRps} req/s.`);
      why = await col.run(() => {
        if (!lost()) return false;
        if (!GATE.ready() && !ledger.incomplete) planExpired = true;
        return true;
      });
      if (!accountingStop('tipsport', 'Tipsport', ledger))
        say(why === 'session'
          ? (col.freshSessionRetry
            ? 'Tipsport: čerstvá relácia po obnove dostala 401 SESSION_DOES_NOT_EXIST (1/1 opakovanie) – otváram novú.'
            : 'Tipsport: relácia vypršala (401 SESSION_DOES_NOT_EXIST) – otváram novú.')
          : why === 'page' ? 'Tipsport: stránka neodpovedá – otváram ju znova.' : 'Tipsport: karta bola zatvorená – otvorím novú.');
    } catch (e) {
      accountingStop('tipsport', 'Tipsport', ledger);
      if (coopBootRefused(col, ledger)) { await sleep(500); continue; }
      say('Tipsport: ' + (tipsport.connected ? 'spojenie s Chrome sa prerušilo' : 'reláciu sa nepodarilo pripraviť') + ' (' + (e.message || e) + ').');
    } finally {
      tipsport.connected = false; tipsport.collector = null; tipsport.budgetSample = null; tipsport.ledger = null;
      if (col) col.disposed = true;
      // Intercept sa odpojí len po preukázanom zániku targetu; inak relácia ostane na živej karte a zdroj
      // sa zastaví (fail closed), aby stránka neposielala HTTP bez Fetch.
      const gone = await closeOwnTarget(tab);
      if (gone) {
        try { ledger && ledger.detach(); } catch (_) {}
        try { tab && tab.s.close(); } catch (_) {}
      } else if (tab && tab.targetId) {
        stopSite('tipsport', 'Tipsport', 'kartu sa nepodarilo potvrdene zavrieť; intercept ostáva na živej karte');
      }
    }
    // Opakovaná inicializácia bez dlhšieho úspešného zberu nesmie tvoriť slučku nových relácií.
    retries = tipsportRetries(retries, ready ? now() - ready : 0, why, planExpired, col);
    await sleep(Math.min(900, 5 * 2 ** retries) * 1000);
  }
}

// --- Tipos: neprihlásená karta na tipkurz.etipos.sk, jedna požiadavka naraz (tipos.mjs).
// Kľúč relácie si kolektor bootstrapuje vlastným fetchom stránky (tipos.mjs _bootstrap); žiadne čítanie
// prevádzky stránky – jej skripty sú pri kontrolovanom zdroji zakázané a nič samé neposielajú.
const stake = {collector: null, connected: false};
// --- Stake životný cyklus (stake-lifecycle.mjs): vypnutie zdroja ZAVRIE vlastný target aj izolovaný kontext
// (žiadne skryté pozadie stránky počas zákazu), rozpracované čítania zomrú s reláciou, zastarané položky
// sa z fronty neodosielajú a znovuotvorenie ide vždy do novej generácie. Detail v RESEARCH.md §6.4.

// Centrálny prístup (bookmakers.stake.enabled / rozpočet, C7): vyhodnocuje sa v správcovi vlastníctva
// pred vytvorením kontextu/targetu – nielen v plánovači dotazov. Bez centrálnej konfigurácie legacy režim
// (povolené); zadaná konfigurácia, ktorú sa nepodarí načítať/vyhodnotiť, je budget_failure = zákaz bez fallbacku.
function stakeAccess() {
  const pathCfg = process.env.SUREBET_BOOKMAKERS_CONFIG || cfg.raw.bookmakers_config || '';
  if (!pathCfg) return {blocked: null};
  try {
    const bk = loadBookmakerConfig({configPath: pathCfg, legacyCfg: cfg.raw}).bookmakers?.stake;
    if (!bk) return {blocked: null};
    if (bk.enabled === false) return {blocked: 'central_disabled'};
    if (!(Number(bk.effective_ceiling_rps) > 0)) return {blocked: 'budget_zero'};
    return {blocked: null};
  } catch (_) {
    if (!stakeAccess.warned) { stakeAccess.warned = true; say('Stake: konfiguráciu stávkoviek neviem načítať – beriem to ako zákaz (budget_failure).'); }
    return {blocked: 'budget_failure'};
  }
}
// Súbory sa čítajú pri každom vyhodnotení – memoizácia na 5 s, aby 1s hlídač neprečítal disk zbytočne.
const memo = fn => { let at = 0, val; return () => { const n = now(); if (n - at >= 5) { at = n; val = fn(); } return val; }; };
const stakeAccessMemo = memo(stakeAccess);
const stakeProxyMemo = memo(() => resolveSiteProxy('stake'));

// Generácia kolekčnej epizódy podľa plánu brány (server číslo, nie lokálne). 0 je PLATNÉ číslo generácie, ale
// NEČERSTVÝ/neautentizovaný plán ani chýbajúca generácia NIE JE oprávnenie zbierať – vtedy sa neotvára a staré
// zachytenia sa neodosielajú. Bez čerstvého plánu brány (`GATE.ready()`) generácia neplatí.
function stakeServerGen() {
  if (!GATE.ready()) return null;
  const raw = plan && plan.generation && plan.generation.stake;
  return isServerGeneration(raw) ? raw : null;   // STRIKTNE celé číslo >= 0 (false/'0'/null sa neprijímajú)
}
// Či hlava generácie nesie udelený grant (podľa rovnako čerstvého plánu ako serverGen). Bez plánu alebo
// bez údaja = fail closed true: vyššia hlava sa považuje za cudzie vytlačenie, nie za obnoviteľný bump.
function stakeServerClaimed() {
  if (!GATE.ready()) return true;
  const raw = plan && plan.generation_claimed && plan.generation_claimed.stake;
  return raw !== false;
}
function stakeLifecycleReport() {
  // Generácia je identita EPIZÓDY (CAS grant), nie čerstvého plánu: stop ACK zrevokovanej epizódy musí
  // korelovať s epizódou, ktorá sa zastavuje – Inspector tak vie rozlíšiť ukončenie starého producenta.
  return {site: 'stake', phase: stakeLc.phase, generation: stakeLc.episodeGen, at: Math.round((stakeLc.phaseAt || now()) * 1000) / 1000,
    ...(stakeLc.status === 'uncertain' && stakeLc.lastError ? {detail: String(stakeLc.lastError).slice(0, 120)} : {})};
}
// Kurzové položky Stake vo vlastnej fronte Stake: purge pri odvolaní generácie (všetky sú pre-revoke captures),
// gate pri zachytení. Stavové/blokovacie/telemetrické značky sa NIKDY nečistia – lifecycle ACK
// musí doraziť bráne aj počas zákazu. Ostatné stávkovky sú úplne nedotknuté.
function purgeStakeQueue() {
  const n = router.purge('stake', isStakeOddsItem);
  if (n) say('Stake: odvolaná generácia – z fronty odosielania zahodených ' + n + ' zastaraných položiek (nesmú sa publikovať).');
}
function stakeStaleWarn() {
  if (stakeStaleWarn.told) return;
  stakeStaleWarn.told = true;
  say('Stake: položky mimo aktívnej generácie sa neodosielajú (zastaraná/možná generácia).');
}
async function stakeUpload(item, capturedLease, opts = false) {
  const url = String(item && item.url || '');
  // Root generácia epizódy pre VŠETKY stake položky (aj deny/state/traffic markery): striktný fencing brány
  // ich bez nej zahodí. Vyznačuje sa generácia epizódy pri emisii – stop ACK/marker zhasnutej epizódy nesie
  // jej generáciu a brána ho správne zafence-uje (koreláciu robí Inspector podľa hlásenia samotného).
  // Vyznačená generácia sa nikdy neprepisuje (jednorázové bindGeneration).
  if (STAKE_HOST_RE.test((() => { try { return new URL(url).hostname; } catch (_) { return ''; } })())
      && isServerGeneration(stakeLc.episodeGen) && item.generation === undefined) {
    item.generation = stakeLc.episodeGen;
  }
  if (url.endsWith('/__surebet_state')) {
    try {
      let host = '';
      try { host = new URL(url).hostname; } catch (_) {}
      if (STAKE_HOST_RE.test(host)) {
        item.data = {...(item.data && typeof item.data === 'object' ? item.data : {}), lifecycle: stakeLifecycleReport()};
      }
    } catch (_) {}
  } else if (isStakeOddsItem(item)) {
    // Proveniencia: kurz musí prísť z PRESNE toho istého lease objektu, ktorý kartu otvoril (nie z aktuálneho
    // meniteľného lease) – inak sa neodošle. Vyznačí sa generáciou GRANTU; staré zachytenie sa nikdy nepreznačí.
    const r = acceptOddsCapture(item, {capturedLease, currentLease: stakeLc.lease(), phase: stakeLc.phase, currentGen: stakeServerGen()});
    if (!r.ok) { stakeStaleWarn(); return false; }
  }
  return upload(item, opts);
}

// --- Stake epizodický grant (CAS voči bráne). Záznam epizódy je jediná perzistovaná autorita pokračovania:
// zapisuje sa atomicky (tmp + rename + fsync súboru aj adresára) a nikdy sa nečíta ako oprávnenie bez CAS.
function readEpisodeRecord() {
  let raw;
  try { raw = fs.readFileSync(STATE, 'utf8'); } catch (e) {
    if (e && e.code === 'ENOENT') return null;      // prvý štart: žiadny záznam je legitímny
    throw e;                                        // nečitateľný súbor != žiadna epizóda (fail closed)
  }
  const st = JSON.parse(raw) || {};                 // poškodený JSON vyhodí – tichý bootstrap je zakázaný
  const rec = st.stake_episode;
  if (rec === undefined || rec === null) return null;
  if (typeof rec !== 'object') throw new Error('stake_episode má cudzí tvar');
  return rec;
}
async function writeEpisodeRecord(rec) {
  return withStateLock(async () => {
    let st = {};
    try { st = JSON.parse(fs.readFileSync(STATE, 'utf8')) || {}; } catch (e) {
      if (!e || e.code !== 'ENOENT') throw e;       // poškodený súbor sa nesmie „opraviť“ prepisom – záznam by sa zahodil
    }
    if (rec === null) delete st.stake_episode; else st.stake_episode = rec;
    writeStateFile(st);
  });
}
// CAS transport: 200 = grant (advanced = novo udelený, false = replay potvrdený), 409 = konflikt hlavy
// s autoritatívnou generáciou; ostatné = transportná chyba (retry s tou istou dvojicou).
async function stakeCasPost(previous, claim) {
  let response;
  try {
    response = await api('/api/ingest-stake-generation', {method: 'POST',
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify({previous, claim})});
  } catch (e) { throw new Error('CAS: brána nedostupná (' + (e && e.message || e) + ')'); }
  if (response.status === 409) {
    const body = await response.json().catch(() => ({}));
    return {kind: 'conflict', generation: Number.isSafeInteger(body.generation) ? body.generation : null,
      claimed: body.claimed !== false, error: typeof body.error === 'string' ? body.error : null};
  }
  if (!response.ok) throw new Error('CAS: registrácia epizódy zlyhala (HTTP ' + response.status + ')');
  const body = await response.json().catch(() => ({}));
  return {kind: 'ok', generation: body.generation, advanced: body.advanced === true};
}
const stakeEpisodes = createEpisodeClaimer({
  casPost: stakeCasPost,
  randomToken: () => randomUUID(),
  planned: () => stakeServerGen(),
  readRecord: readEpisodeRecord,
  writeRecord: writeEpisodeRecord,
  now,
});

const stakeRes = new TargetResources();
let stakeResLast = null;
const stakeLc = createStakeLifecycle({
  base: cfg.base, say, now,
  listTabs: b => listTabs(b),
  closeTab: (b, id) => closeTab(b, id),
  openBrowserSession: async () => new Session((await version(cfg.base)).webSocketDebuggerUrl).open(),
  openTabSession: info => new Session(info.webSocketDebuggerUrl).open(),
  readState: () => { try { return JSON.parse(fs.readFileSync(STATE, 'utf8')) || {}; } catch (e) {
    if (e.code === 'ENOENT') return {};
    if (!stakeLc._stateWarned) { stakeLc._stateWarned = true; say('Stake: súbor vlastníctva sa nedá načítať; nič neotváram.'); }
    throw e;
  } },
  writeState: (_, id) => withStateLock(() => {
    const st = JSON.parse(fs.readFileSync(STATE, 'utf8'));
    if (st.tabs?.stake !== id) throw new Error('Záznam vlastníctva sa počas upratovania zmenil.');
    delete st.tabs.stake;
    if (st.routes) delete st.routes.stake;
    writeStateFile(st);
  }),
  resolveProxy: () => stakeProxyMemo(),
  isOff: () => off('stake'),
  access: () => stakeAccessMemo(),
  serverGen: () => stakeServerGen(),
  serverClaimed: () => stakeServerClaimed(),
  claimEpisode: stakeEpisodes.claimEpisode,
  revokeEpisode: stakeEpisodes.revokeEpisode,
  forfeitEpisode: stakeEpisodes.forfeitEpisode,
  makeTab: async (session, proxy, grant) => {
    const tab = new Tab(session);
    await tab.prepare();
    await metered('stake', tab, grant);
    return tab;
  },
});
SHUTDOWN_HOOKS.push(async () => {
  if (!cfg.sites.includes('stake')) return;
  await stakeLc.shutdown();
  if (stakeLc.phase !== 'stopped') throw new Error('stake_stop_incomplete');
});
// Karty zdrojov s rozpočtom sa pri ukončení programu zatvárajú: inak by ich natívne časovače bežali ďalej
// bez interceptu a mimo rozpočtu. Bet365 karty (fast/lists/detail*) ostávajú otvorené ako doteraz – zber je
// plánovaný programom a pri ukončení nič nebeží (bez rozpočtu reference_only). Zatvorenie je best-effort:
// nezdar neblokuje koniec programu a po reštarte záznam v state.json ukazuje na kartu, ktorá sa otvorí znova.
SHUTDOWN_HOOKS.push(async () => {
  const ids = Object.entries(ownedTargets).filter(([name]) => siteKeyForTab(name) !== 'bet365').map(([, id]) => id).filter(Boolean);
  await Promise.all(ids.map(id => closeTab(cfg.base, id).catch(() => {})));
});
let stakeReportedPhase = '';
function stakeEmitReport() {
  stakeUpload({url: STAKE_ORIGIN + '/__surebet_state', body: null, data: {}, captured_at: now()});
}
// Hlídač vypnutia/zmeny trasy/zlyhaného zatvorenia – nezávisle od slučky zberača (rýchla reakcia ~1 s).
function stakeMaintain() {
  stakeLc.enforce().catch(() => {});
  if (stakeLc.phase !== 'running') purgeStakeQueue();               // mimo zberu vo fronte nemá byť žiadna kurzová položka Stake
  if (stakeLc.phase !== stakeReportedPhase) {
    stakeReportedPhase = stakeLc.phase;
    if (stakeLc.phase !== 'running') stakeEmitReport();             // zastavenie hlási hneď; running jazdí na stavových uploadoch kolektora
  }
}


async function stakeLoop() {
  const st = collectorState('stake');
  const d = {now, sleep, upload: stakeUpload, plan: () => plan, say, cfg: siteCfg('stake'), api,
    off: () => off('stake'), resources: () => stakeResLast, ...st};
  let cleaned = false;
  for (;;) {
    await stakeLc.cleanupStartup().then(ok => { if (ok !== false) cleaned = true; }).catch(() => {});
    if (cleaned) break;
    stakeEmitReport();
    await sleep(5000);                                // Chrome ešte nebeží – cleanup sa zopakuje, nič sa neotvorí
  }
  setInterval(stakeMaintain, 1000);
  for (;;) {
    if (stakeAccessMemo().blocked || off('stake') || st.paused()) { await sleep(5000); continue; }
    if (!await coopReady('stake')) { await sleep(500); continue; }
    // Bez explicitnej generácie z čerstvého plánu brány (a bez oprávnenia po odvolaní) sa karta neotvára.
    if (stakeServerGen() === null) {
      if (!stake.toldGen) { stake.toldGen = true; say('Stake: čakám na generáciu z čerstvého plánu brány – kým nepríde, kartu neotváram.'); }
      await sleep(5000); continue;
    }
    let lease = null, ledger = null, col = null, standby = false;
    try {
      await version(cfg.base);
      lease = await stakeLc.open();
      const tab = lease.tab;
      ledger = new ResourceLedger();
      // Strata epizódy: len DOKÁZANÉ vytlačenie (plán hlási vyššiu generáciu) ukončí zber pre generáciu;
      // oneskorený/chýbajúci plán je pauza publikácie (acceptOddsCapture), nie strata – enforce rozhodne.
      const lost = () => off('stake') || !!stakeAccessMemo().blocked || stakeLc.phase !== 'running' ||
        stakeLc.lease() !== lease || (isServerGeneration(stakeServerGen()) && stakeServerGen() > lease.serverGen) ||
        tab.closed || !!ledger.incomplete;
      col = new StakeCollector({...d, off: lost, networkPaced: true, generation: lease.serverGen,
        uploadQueue: router.get('stake'),
        evalAsync: e => ledger.evaluate(tab, e, 30000), upload: (item, opts) => stakeUpload(item, lease, opts)});
      if (!networkPacedConfirmed(col)) {
        if (!stake.toldPaced) {
          stake.toldPaced = true;
          say('Stake: kolektor nepotvrdil networkPaced – kartu neotváram (pozadie stránky by obchádzalo rozpočet alebo by sa tempo počítalo dvakrát). Nasadená verzia kolektora je stará.');
        }
        await stakeLc.close('no-network-paced', {revoke: false}).catch(() => {});
        continue;
      }
      // Jediný permit (browser-budget.mjs) aj pre načítanie stránky, jej vlastné HTTP časovače a GraphQL.
      // Bez zásahu do URL/hlavičiek; chyba permitu = požiadavka zlyhá (fail closed). Skripty stránky sú
      // zakázané ešte pred interceptom (Stake nepotrebuje jej beh – zber robí Runtime.evaluate) a brána
      // zamietne čokoľvek mimo siete zdroja skôr, než sa minie rozpočet.
      const permit = createBudgetPermit({col, lost, ledger, site: 'stake'});
      await tab.prepare({scripts: false});
      const stakeGate = params => {
        try {
          if (!admitType(params, ledger.mainFrameId)) return false;
          const u = params && params.request && params.request.url || '';
          return !/^https?:/i.test(u) || new URL(u).origin === STAKE_ORIGIN;
        } catch (_) { return false; }
      };
      await attachProxyAuth(tab.s, lease.proxy, permit, stakeGate);
      // Účtovníctvo kontextov (resource-ledger.mjs) musí byť pripojené pred navigáciou; bez úplnosti sa
      // karta zavrie cez životný cyklus a zber sa neobnoví.
      await ledger.attach(tab.s, {permit, origin: STAKE_ORIGIN});
      if (!ledger.ready) {
        accountingStop('stake', 'Stake', ledger);
        await stakeLc.close('net-accounting-incomplete', {revoke: false}).catch(() => {});
        continue;
      }
      stakeRes.reset(); stakeResLast = null;
      if (await tab.navigate(STAKE_HOME, () => off('stake') || st.paused() || stakeAccessMemo().blocked) === false) { await stakeLc.close('navigate-denied', {revoke: true}).catch(() => {}); continue; }
      if (coopBootRefused(col, ledger)) throw Error('coop_standby');
      await checkLanding(tab, ledger);
      wireTransportTiming({session: tab.s, col});      // kauzálne časovanie transportu cez CDP (merací režim tempa)
      if (lost()) { accountingStop('stake', 'Stake', ledger); await stakeLc.close('permit-lost', {revoke: true}); continue; }
      stake.collector = col; stake.connected = true; stake.ledger = ledger;
      say('Stake: karta pripravená, zber beží (tempo najviac ' + col.rate.toFixed(1) + '/s).');
      const why = await col.run(lost);
      const acctStop = accountingStop('stake', 'Stake', ledger);
      if (acctStop) await stakeLc.close('net-accounting-incomplete', {revoke: true}).catch(() => {});
      else if (stakeAccessMemo().blocked || off('stake')) await stakeLc.close('disabled', {revoke: true}).catch(() => {});
      else await stakeLc.close('recycle', {revoke: false}).catch(() => {});   // pády/recyklácia: dáta ostávajú platné
      if (!acctStop) say(why === 'page' ? 'Stake: stránka neodpovedá – otváram ju znova.' : 'Stake: karta bola zatvorená – otvorím novú.');
    } catch (e) {
      accountingStop('stake', 'Stake', ledger);
      standby = coopBootRefused(col, ledger);
      if (!standby && stake.connected) say('Stake: spojenie s Chrome sa prerušilo – skúšam znova.');
      else if (!standby && !stakeAccessMemo().blocked && !stake.told) { stake.told = true; say('Stake: kartu sa nepodarilo pripraviť – skúšam znova každých 5 s.'); }
      try { await stakeLc.close('error', {revoke: false}).catch(() => {}); } catch (_) {}
    }
    stake.connected = false; stake.collector = null; stake.budgetSample = null; stake.ledger = null;
    // Životný cyklus zatvára relácie až po potvrdenom zániku targetu aj kontextu; kým je stav 'uncertain',
    // intercept ostáva na živej karte a účtovníctvo sa neodpája.
    if (stakeLc.status === 'closed') { try { ledger && ledger.detach(); } catch (_) {} }
    await sleep(standby ? 500 : 5000);
  }
}
const tipos = {collector: null, connected: false}, synottip = {collector: null, connected: false};
// Skúška pred nasadením servera: súbor tipos-wanted.json = zoznam čísel zápasov (najviac 400), ktorým sa má sťahovať detail,
// kým ich server sám neposiela v pláne. Bez súboru (alebo s prázdnym zoznamom) platí len plán servera.
const TIPOS_EXTRA = {file: path.join(DATA, 'tipos-wanted.json'), ids: [], at: 0};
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
  const d = {now, sleep, upload, plan: S.site === 'tipos' ? tiposPlan : () => plan, say, cfg: siteCfg(S.site), site: S,
    off: () => off(S.site), api, networkPaced: true};
  try {
    if (S.site === 'synottip') d.auth401 = new SynottipAuth401(path.join(DATA, 'synottip-auth401.json'), now);
    Object.assign(d, collectorState(S.site, S.site === 'synottip'));
  } catch {
    stopSite(S.site, S.label, 'nečitateľný uložený stav zdroja alebo okna HTTP 401');
    return;
  }
  let reportedAt = 0;
  for (;;) {
    if (d.auth401 && (d.auth401.stopped || d.auth401.paused || off(S.site))) {
      if (now() - reportedAt >= 20) {
        reportedAt = now();
        await upload({url: S.origin + '/__surebet_state', body: null, data: {site: S.site, collect: false, auth401: d.auth401.snapshot()}});
      }
      await sleep(5000); continue;
    }
    if (off(S.site) || d.paused()) { await sleep(5000); continue; }
    if (!await coopReady(S.site)) { await sleep(500); continue; }
    let tab = null, col = null, ledger = null;
    try {
      await version(cfg.base);
      ledger = new ResourceLedger();
      col = new TiposCollector({...d, uploadQueue: router.get(S.site),
        evalAsync: e => ledger.evaluate(tab, e, 30000)});
      if (!networkPacedConfirmed(col)) {
        if (!holder.toldPaced) {
          holder.toldPaced = true;
          say(S.label + ': kolektor nepotvrdil networkPaced – kartu neotváram (pozadie stránky by obchádzalo rozpočet alebo by sa tempo počítalo dvakrát). Nasadená verzia kolektora je stará.');
        }
        continue;
      }
      const lost = () => off(S.site) || d.auth401?.stopped || col.disposed || !tab || tab.closed || !!ledger.incomplete;
      const permit = createBudgetPermit({col, lost: () => lost() || d.paused(), ledger, site: S.site});
      tab = await ownTab(S.site, S.site !== 'synottip' ? permit : async () => {
        const granted = await permit();
        if (!granted) col.refused++;
        return granted;
      }, ledger, S.origin);
      // zákaz alebo pauza (30 min stop / Retry-After) mohli prísť počas otvárania karty: nič neotvárať
      if (off(S.site) || d.paused()) continue;
      // Token relácie stránka pri zakázaných skriptoch sama nezíska – bootstrapuje ho lenive kolektor
      // vlastným fetchom GetLiveInitData (tipos.mjs _bootstrap) v tej istej stránke; žiadne čítanie prevádzky.
      if (S.site === 'synottip') observeSynottipDocument(tab.s, ledger.mainFrameId, S.origin,
        row => say('Synottip: main_document ' + JSON.stringify(row)));
      if (await tab.navigate(S.origin + '/', () => off(S.site) || d.paused()) === false) continue;
      if (coopBootRefused(col, ledger)) { await sleep(500); continue; }
      await checkLanding(tab, ledger);
      wireTransportTiming({session: tab.s, col});      // kauzálne časovanie transportu cez CDP (merací režim tempa)
      holder.collector = col; holder.connected = true; holder.ledger = ledger;
      say(S.label + ': karta pripravená, zber beží (najviac ' + col.rate.toFixed(1) + ' požiadavky/s, zoznam športu každých ' + col.listSec + ' s).');
      const why = await col.run(lost);
      if (!accountingStop(S.site, S.label, ledger))
        say(why === 'page' ? S.label + ': stránka neodpovedá alebo jej relácia vypršala – otváram ju znova.' : S.label + ': karta bola zatvorená – otvorím novú.');
    } catch (e) {
      accountingStop(S.site, S.label, ledger);
      if (coopBootRefused(col, ledger)) { await sleep(500); continue; }
      if (holder.connected) say(S.label + ': spojenie s Chrome sa prerušilo (' + (e.message || e) + ') – skúšam znova.');
      else if (!holder.told) { holder.told = true; say(S.label + ': kartu sa nepodarilo pripraviť (' + (e.message || e) + ') – skúšam znova každých 5 s.'); }
    } finally {
      holder.connected = false; holder.collector = null; holder.budgetSample = null; holder.ledger = null;
      if (col) { if (typeof col.stop === 'function') col.stop(); else col.disposed = true; }
      // Intercept sa odpojí len po preukázanom zániku targetu; inak relácia ostane na živej karte a zdroj
      // sa zastaví (fail closed), aby stránka neposielala HTTP bez Fetch.
      const gone = await closeOwnTarget(tab);
      if (gone) {
        try { ledger && ledger.detach(); } catch (_) {}
        try { tab && tab.s.close(); } catch (_) {}
      } else if (tab && tab.targetId) {
        stopSite(S.site, S.label, 'kartu sa nepodarilo potvrdene zavrieť; intercept ostáva na živej karte');
      }
    }
    await sleep(5000);
  }
}

// Samoobnova: keď sa zmení súbor programu (nahrá sa nová verzia), program skončí s kódom 75 a spúšťací súbor ho hneď
// spustí znova – nikto nemusí nič zatvárať. Okno Chrome zostáva otvorené.
const SELF = ['main.mjs', 'core.mjs', 'cdp.mjs', 'plan.mjs', 'queue.mjs', 'traffic.mjs', 'adaptive-rate.mjs', 'nike.mjs', 'tipsport.mjs', 'fortuna.mjs', 'doxx.mjs', 'chance.mjs', 'tipos.mjs', 'tipsport-gateway.mjs', 'tipsport-cells.mjs', 'tipsport-plan.mjs', 'tipsport-verify.mjs', 'stake.mjs', 'stake-lifecycle.mjs', 'target-resources.mjs', 'browser-budget.mjs', 'resource-ledger.mjs', 'transport-timing.mjs', 'bookmaker-config.mjs', 'proxy.mjs', 'blocked.mjs', 'overlap.mjs', 'pool.mjs'].map(f => path.join(HERE, f));
SELF.push(path.join(HERE, 'synottip-auth401.mjs'), path.join(HERE, 'synottip-document.mjs'));
// Samoobnova sleduje všetky importované moduly (aj tranzitívne: proxy/blocked/overlap/pool/tipsport-* zdroje
// ovplyvňujú rozpočet a trasy, takže ich zmena musí reštartovať program rovnako) plus centrálne konfigurácie –
// zmena rozpočtov/povolení v bookmakers.json alebo source_budgets.json teda nabehne bez zásahu človeka.
if (cfg.central) {
  SELF.push(cfg.raw.bookmakers_config);
  SELF.push(DEFAULT_BUDGETS_PATH);
}
const mtimes = () => SELF.map(f => { try { return fs.statSync(f).mtimeMs; } catch (_) { return 0; } }).join(',');
const startMtimes = mtimes();
// Zastavenie na diaľku: súbor stop.txt s obsahom „1“ -> program skončí (spúšťací súbor ho už znova nespustí).
const STOP = path.join(DATA, 'stop.txt');
const stopPollTimer = setInterval(() => { try { if (fs.readFileSync(STOP, 'utf8').trim() === '1') { fs.writeFileSync(STOP, '0'); shutdown('Zastavené na požiadanie (stop.txt). Okná Bet365 môžeš zavrieť.'); } } catch (_) {} }, 3000);
const mtimePollTimer = setInterval(() => { if (mtimes() !== startMtimes) { shutdown('Našiel som novú verziu programu – spúšťam znova.', 75); } }, 5000);
if (process.env.SUREBET_MAIN_NO_AUTOSTART === '1') {
  stopPollTimer.unref();
  mtimePollTimer.unref();
}

// Meranie a zápis používajú tých istých držiteľov kariet. Permit už započítal aj
// pozadie, ide len o telemetriu bez ďalšieho zásahu do regulácie tempa.
export function sampleBudget(key, holder, nowFn = now) {
  const col = holder.collector;
  feedBackground(holder, col, nowFn);
  const rate = col && (col.adaptive || col.limiter);
  return {
    connected: !!holder.connected,
    off: off(key) || null,
    network_paced: col ? col.networkPaced === true : null,
    admitted: col ? col.admitted || 0 : 0,
    own_requests: col && col.stat ? col.stat.requests ?? null : null,
    ...(key === 'nike' ? {empty_details: holder.connected
      ? col?.emptyDetailSnapshot?.(holder.budgetSample.at, holder.generation) ?? null : null} : {}),
    ...(key === 'synottip' ? {full_attempts: holder.connected ? col?.fullAttemptSnapshot?.() ?? null : null} : {}),
    actual_rps: col && Number.isFinite(col.actualRps) ? Math.round(col.actualRps * 100) / 100 : null,
    background_rps: col && Number.isFinite(col.backgroundRps) ? Math.round(col.backgroundRps * 100) / 100 : null,
    current_rps: rate && Number.isFinite(rate.current) ? Math.round(rate.current * 100) / 100 : null,
    hard_rps: rate && Number.isFinite(rate.hard) ? rate.hard : null,
    accounting: holder.ledger ? holder.ledger.snapshot() : null,
    upload: router.siteSummary(key),
  };
}

// A reader holding the previous file can finish reading that complete snapshot.
function writeStatus(snapshot) {
  const data = JSON.stringify(snapshot);
  const temp = path.join(DATA, `.status-${randomUUID()}.tmp`);
  const fd = fs.openSync(temp, 'wx', 0o600);
  try {
    try { fs.writeFileSync(fd, data); }
    finally { fs.closeSync(fd); }
    fs.renameSync(temp, path.join(DATA, 'status.json'));
  } catch (error) {
    try { fs.unlinkSync(temp); } catch (_) {}
    throw error;
  }
}

async function main() {
  const b365 = cfg.sites.includes('bet365');
  if (b365) domSrc();
  const planner = cfg.standalone ? new StandalonePlanner(() => plan, now, {detailHours: cfg.detailHours, skip: cfg.skip, serverTargets: cfg.serverTargets, sports: cfg.sports, hints: cfg.raw.server_hints !== false}) : new Planner(() => plan, now);
  say('Automat', VERSION, cfg.name ? '(meno ' + cfg.name + ')' : '', '· zbiera:', cfg.sites.join(', '), '· server', cfg.server, '· Chrome', cfg.base, cfg.raw.collect_all === true ? '· collect_all (bez orezania)' : '', cfg.standalone ? '· Bet365 NEZÁVISLÝ režim (plán si zostavuje sám)' : '· Bet365 plán zo servera');
  await loadPlan();     // zakázané stránky (plan.disabled) treba poznať skôr, než ktorýkoľvek zberač niečo otvorí
  // Bez čerstvého plánu brány sa nezbiera (plan.mjs) – čakanie musí byť vidno v okne aj v logu, nie ticho.
  if (GATE.gateway()) {
    let told = 0;
    while (!GATE.ready() && !shuttingDown) {
      if (now() - told >= 30) {
        told = now();
        say('Čakám na platný plán z brány (' + (GATE.state().error || 'zatiaľ nič neprišlo') + ') – nič nezbieram.');
        try { writeStatus({at: Math.round(now()), version: VERSION, standalone: cfg.standalone, plan_age: null,
          plan_mode: GATE.state().mode, plan_valid: false, plan_error: GATE.state().error || 'čakám na prvý plán brány', denied: DENY.all(), marker_pending: POSTER.pending(),
          stop: 'Čakám na platný plán z brány – nič nezbieram', connected: false}); } catch (_) {}
      }
      await sleep(1000);
      await loadPlan();
    }
  }
  if (cfg.sites.includes('nike')) siteLoop(nike, 'nike', 'Niké', NIKE_HOME, NikeCollector, 30000);
  if (cfg.sites.includes('tipsport')) tipsportLoop();
  if (cfg.sites.includes('fortuna')) siteLoop(fortuna, 'fortuna', 'Fortuna', FORTUNA_HOME, FortunaCollector);
  if (cfg.sites.includes('doxxbet')) siteLoop(doxx, 'doxxbet', 'DOXXbet', DOXX_HOME, DoxxCollector);
  // Chance: karta sa otvorí LEN s výslovne schváleným rozpočtom z centrálnej konfigurácie (fail closed
  // ako Tipsport) – bez centrály, bez enabled===true alebo s neplatnými stropmi sa neotvorí vôbec
  // (žiadna navigácia ani fetch bez explicitného platného rozpočtu; kolektor je tiež fail closed).
  if (cfg.sites.includes('chance')) {
    const bc = cfg.central && cfg.central.chance;
    if (!cfg.central || bc?.enabled !== true || bc.authoritative_source !== 'bookmakers.json'
        || !(Number(bc.operator_desired_max_rps) > 0 && Number(bc.authorized_max_rps) > 0
             && Number(bc.effective_ceiling_rps) > 0 && Number(bc.technical_max_rps) > 0)) {
      say('Chance: chýba výslovne schválený rozpočet v centrálnej konfigurácii; kartu neotváram (fail closed).');
    } else {
      siteLoop(chance, 'chance', 'Chance', CHANCE_HOME, ChanceCollector);
    }
  }
  if (cfg.sites.includes('tipos')) tiposLoop();
  if (cfg.sites.includes('stake')) stakeLoop();      // 13. 11. 2026: len prematch; životný cyklus v stake-lifecycle.mjs
  // Synottip beží spolu s Tiposom (rovnaký zberač); vypnutie: "synottip": false v config.json. Samostatne: "synottip" v sites.
  if (cfg.sites.includes('synottip') || (!cfg.central && cfg.sites.includes('tipos') && cfg.raw.synottip !== false)) tiposLoop(TIPOS_SITES.synottip, synottip);
  if (cfg.standalone && b365) {
    // Stav nezávislého režimu (katalóg líg, kedy bola ktorá liga čítaná, známe zápasy) prežije reštart programu.
    const SFILE = path.join(DATA, 'standalone.json');
    try { planner.load(JSON.parse(fs.readFileSync(SFILE, 'utf8'))); } catch (_) {}
    let saved = 0;
    setInterval(() => { if (planner.changed > saved) { saved = now(); try { fs.writeFileSync(SFILE + '.tmp', JSON.stringify(planner.dump())); fs.renameSync(SFILE + '.tmp', SFILE); } catch (_) {} } }, 30000);
  }
  setInterval(loadPlan, 1000);
  setInterval(() => { void router.flush(); }, 250);
  if (b365) setInterval(() => heartbeat(planner), 9000);      // hlásenie „cdp“ uspí Bet365 automat v rozšírení – len keď Bet365 naozaj čítame
  if (b365 && RECEIVER) setInterval(pollReceiver, 5000);      // blokácie, ktoré vidí rozšírenie (receiver /status)
  setInterval(sendTraffic, 30000);      // kumulatívne počítadlá prenosu kariet -> brána -> Inspector (história je tam)
  setInterval(() => {
    const l = stats.lanes, c = nike.collector, tc = tipsport.collector, s = cfg.standalone && b365 ? planner.stats() : null;
    const fc = fortuna.collector;
    const budgets = {};
    for (const [key, holder] of Object.entries({nike, fortuna, doxxbet: doxx, tipsport, tipos, synottip, stake, chance})) {
      if (BUDGET_SITES.has(key) || holder.collector) budgets[key] = sampleBudget(key, holder);
    }
    const bg = x => Number.isFinite(x && x.backgroundRps) ? ' · pozadie ' + x.backgroundRps.toFixed(2) + '/s' + (Number.isFinite(x.actualRps) ? ' z ' + x.actualRps.toFixed(2) + '/s' : '') : '';
    const oc = tipos.collector;
    if (oc) say(`${oc.S.label}: požiadaviek ${oc.stat.ok} (zoznamy ${oc.stat.lists}, detaily ${oc.stat.details}) · zápasov v zoznamoch ${oc.events} · chyby ${oc.stat.fail + oc.stat.timeout}` +
      ` · tempo ${oc.rate.toFixed(1)}/s` + (oc.blocked() ? ' · ⛔ stojí ešte ' + Math.max(0, Math.round((oc.blockedUntil - now()) / 60)) + ' min' : '') + (oc.stat.err ? ' · ' + oc.stat.err : '') + bg(oc));
    const sy = synottip.collector;
    if (sy) {
      const s = sy.stat, left = Math.ceil(Math.max(sy.blockedUntil, sy.limiter.backoff) - now());
      const pause = !sy.blocked() ? '' : left > 0 ? ` · stojí ešte ${left} s` : ' · zber zastavený';
      say(`${sy.S.label}: požiadaviek ${s.requests} API · úspešné ${s.ok} (zoznamy ${s.lists}, detaily ${s.details}) · zápasov v zoznamoch ${sy.events} · chyby ${s.fail + s.timeout}` +
        ` · tempo ${sy.rate.toFixed(2)}/s` + pause + (s.err ? ' · ' + s.err : '') + bg(sy));
    }
    const sk = stake.collector;
    // Vzorka zdrojov vlastného targetu (renderer vlákno + JS heap, nie OS CPU/RSS): len keď karta žije.
    void stakeLc.sampleResources(stakeRes, m => { stakeResLast = m; });
    if (sk) say(`Stake: požiadaviek ${sk.stat.requests} (OK ${sk.stat.ok}, prehľady ${sk.stat.discoveries}, dokončené prechody ${sk.stat.passes}, detaily ${sk.stat.details}) · turnajov v pláne ${sk.tours.size} · chyby ${sk.stat.fail + sk.stat.timeout} (GraphQL ${sk.stat.gql_errors}, neplatné ${sk.stat.invalid}, timeout ${sk.stat.timeout})` +
      ` · tempo ${sk.rate.toFixed(1)}/s` + (sk.blocked() ? ' · ⛔ stojí ešte ' + Math.max(0, Math.round((sk.blockedUntil - now()) / 60)) + ' min' : '') + (sk.stat.err ? ' · ' + sk.stat.err : '') +
      (stakeResLast && stakeResLast.js_heap_bytes != null ? ' · heap ' + Math.round(stakeResLast.js_heap_bytes / 1048576) + ' MB' : '') + bg(sk));
    if (fc) say(`Fortuna: požiadaviek ${fc.stat.ok} (zoznamy ${fc.stat.lists}, detaily ${fc.stat.details}) · zápasov ${fc.stat.events} · chyby ${fc.stat.fail + fc.stat.timeout}` +
      ` · tempo ${fc.rate.toFixed(1)}/s` + (fc.blocked() ? ' · ⛔ blokované ešte ' + Math.max(0, Math.round((fc.blockedUntil - now()) / 60)) + ' min' : '') + bg(fc));
    const dc = doxx.collector;
    if (dc) say(`DOXXbet: požiadaviek ${dc.stat.ok} (zoznamy ${dc.stat.lists}, detaily ${dc.stat.details}) · zápasov ${dc.stat.events} · chyby ${dc.stat.fail + dc.stat.timeout}` +
      ` · tempo ${dc.rate.toFixed(1)}/s` + (dc.blocked() ? ' · ⛔ blokované ešte ' + Math.max(0, Math.round((dc.blockedUntil - now()) / 60)) + ' min' : '') + bg(dc));
    if (tc) say(`Tipsport: požiadaviek ${tc.stat.ok} (zoznamy ${tc.ops.discovery.ok}, pohľady ${tc.ops.view.ok}, detaily ${tc.ops.detail.ok}, overenia ${tc.verifyReg.stats.confirmed} ✓/${tc.verifyReg.stats.failed} ✗) · chyby ${tc.stat.fail + tc.stat.timeout}` +
      ` · tempo ${tc.rate.toFixed(2)}/s` + (tc.blocked() ? ' · ⛔ blokované ešte ' + Math.max(0, Math.round((tc.blockedUntil - now()) / 60)) + ' min' : '') + bg(tc));
    if (c) say(`Niké: požiadaviek ${c.stat.ok} (zoznamy ${c.stat.lists}, detaily ${c.stat.details}) · zápasov v zoznamoch ${c.stat.events} · chyby ${c.stat.fail + c.stat.timeout}` +
      ` · tempo ${c.rate.toFixed(1)}/s` + (c.blocked() ? ' · ⛔ blokované ešte ' + Math.max(0, Math.round((c.blockedUntil - now()) / 60)) + ' min' : '') + bg(c));
    if (b365) say(`navštívené ${stats.done} (overenia ${stats.verifies}, zoznamy ${stats.lists_done}) · vynechané ${stats.skipped}` +
      (s ? ` · ligy a turnaje: ${s.ok} so zápasmi (tenis ${s.tennis}), ${s.empty} prázdnych, ${s.fresh} nových · futbalové zápasy: ${s.fixtures} (do 24 h ${s.soon}) · obsah Bet365: ${s.content}` : '') +
      ` · karta 1: ${l.fast?.reason || '–'} · karta 2: ${l.lists?.reason || '–'}` + (l.detail3 ? ` · karta 3: ${l.detail3.reason}` : '') + (stats.lastSkip ? ' · naposledy vynechané: ' + stats.lastSkip : ''));
    // Stav pre kontrolu bez čierneho okna (žiadne tajné údaje): čo program robí a či server dáta prijíma.
    const uploadAgg = router.summary();
    try { writeStatus({at: Math.round(now()), version: VERSION, standalone: cfg.standalone, plan_age: plan.at ? Math.round(now() - plan.at) : null,
      http_windows: Object.fromEntries([...METERS].map(([key, meter]) => [key, meter.httpWindow()])),
      plan_mode: GATE.state().mode, plan_valid: GATE.state().valid, plan_error: GATE.state().error, denied: DENY.all(), marker_pending: POSTER.pending(),
      done: stats.done, skipped: stats.skipped, verifies: stats.verifies, lists_done: stats.lists_done, stop: stats.stop, connected: stats.connected, last_skip: stats.lastSkip,
      stake: {phase: stakeLc.phase, status: stakeLc.status, generation: stakeLc.generation, server_generation: stakeServerGen(),
        revoked_at: stakeLc.revokedAt || null, stop_proof: stakeLc.stopProof, resource_metrics: stakeResLast, access_blocked: stakeAccessMemo().blocked || null},
      lanes: Object.fromEntries(Object.entries(l).map(([k, v]) => [k, v.reason])), budgets, upload: {queue: uploadAgg.queue, bytes: uploadAgg.bytes, dropped: uploadAgg.dropped, last_ok_age: uploadAgg.last_ok_age, errors: uploadAgg.errors, error: uploadAgg.error, errors_by_code: uploadAgg.errors_by_code}, plan: s}); } catch (_) {}
  }, 30000);
  let downSince = 0, gateStop = '';
  for (;;) {
    if (!b365) { await sleep(60000); continue; }
    if (shuttingDown) { await sleep(1000); continue; }      // ukončenie: nové karty sa už neotvárajú
    // Bez čerstvého plánu brány nič neotvárame (plan.mjs): nevieme, čo je zakázané. Čakáme, kým príde nový.
    if (!GATE.ready()) {
      if (gateStop !== 'plan') { gateStop = 'plan'; say('Čakám na čerstvý plán z brány (' + (GATE.state().error || 'plán vypršal') + ') – Bet365 nič nenavštevujem.'); }
      await heartbeat(planner); await sleep(1000); continue;
    }
    // Brána drží odmietnutie Bet365 aj cez reštart: kým ho operátor nepovolí, automat Bet365 nič nenavštívi.
    const why = DENY.has('bet365') ? 'Bet365 má miestny zákaz – čakám na potvrdenie bránou (surebetctl resume bet365)'
      : GATE.off('bet365') ? 'Bet365 zastavený plánom brány (surebetctl resume bet365)' : '';
    if (why) {
      if (gateStop !== why) { gateStop = why; say('⛔ ZASTAVENÉ:', why); }
      await heartbeat(planner); await sleep(5000); continue;
    }
    if (gateStop) { say('Bet365 je znova povolený – pokračujem.'); gateStop = ''; }
    if (stats.stop) {      // blokácia / výzva na overenie: nič neskúšať, čakať na človeka
      say('⛔ ZASTAVENÉ:', stats.stop, '– po kontrole okna Bet365 tento program zavri a spusti znova.');
      await heartbeat(planner); await sleep(60000); continue;
    }
    try {
      const res = await session(planner);
      downSince = 0;
      // Výzva/blokácia už bola nahlásená bráne v `stopAll` hneď pri zistení (miestny zákaz + fronta hlásení).
      if (res.includes('failed') && !stats.stop) stats.stop = 'Stránky Bet365 sa nenačítavajú; skontroluj okno Bet365';
      else if (!stats.stop && !off('bet365')) say('Karta bola zatvorená alebo Chrome skončil – skúsim sa pripojiť znova.');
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
export {ownTab, ownTabRaw, metered, METERS, closeOwnTarget, wantReceipt, upload, stakeUpload, router, purgeStakeQueue, writeEpisodeRecord, hasValidJsessionCookie, waitOfferSessionReady as waitTipsportSessionReady};
if (process.env.SUREBET_MAIN_NO_AUTOSTART !== '1') {
  main().catch(e => { console.error(e.message || e); process.exit(1); });
}
