/* Fortuna – lokálny diagnostický panel (bez frameworkov a CDN). */
(function () {
'use strict';
/* ------------------------------------------------------- 1. konfigurácia a token */
var CAPS = { rate: 1.0, max_requests: 200, max_matches: 20, live_ws_matches: 10 };
var MARKET_STALE_SEC = 300;
var RAW_LINE_H = 18;
var MAX_KEYS = 40, MAX_ARRAY = 12, MAX_DEPTH = 5;
var MAX_CHANGES = 80;
var MATCH_PAGE = 300;
var STORAGE_KEY = 'fortuna-validation-ui-v1';

function readToken() {
  var m = document.querySelector('meta[name="validation-token"]');
  var v = m ? m.getAttribute('content') : '';
  if (!v) { var c = document.querySelector('meta[name="csrf-token"]'); v = c ? c.getAttribute('content') : ''; }
  if (!v && document.body) v = document.body.getAttribute('data-validation-token') || '';
  return String(v || '').trim();
}
var TOKEN = readToken();

/* ------------------------------------------------------- 2. drobné pomôcky */
var $ = function (sel, root) { return (root || document).querySelector(sel); };
var $$ = function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };
function esc(v) {
  return String(v === null || v === undefined ? '' : v).replace(/[&<>"']/g, function (c) {
    return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
  });
}
function num(v) {
  if (typeof v === 'number') return isFinite(v) ? v : null;
  if (typeof v === 'string' && v.trim() !== '') { var n = Number(v); return isFinite(n) ? n : null; }
  return null;
}
function clampInt(v, min, max, fallback) {
  var n = num(v);
  if (n === null || n !== Math.floor(n)) n = fallback;
  if (n < min) n = min;
  if (n > max) n = max;
  return n;
}
function pick(obj, keys) {
  if (!obj || typeof obj !== 'object') return undefined;
  for (var i = 0; i < keys.length; i++) { var v = obj[keys[i]]; if (v !== undefined && v !== null) return v; }
  return undefined;
}
function pickPath(obj, paths) {
  for (var i = 0; i < paths.length; i++) {
    var cur = obj, ok = true;
    for (var j = 0; j < paths[i].length; j++) {
      var k = paths[i][j];
      if (cur && typeof cur === 'object' && k in cur) cur = cur[k]; else { ok = false; break; }
    }
    if (ok && cur !== undefined && cur !== null) return cur;
  }
  return undefined;
}
function pickPathHit(obj, paths) {
  for (var i = 0; i < paths.length; i++) {
    var cur = obj, ok = true;
    for (var j = 0; j < paths[i].length; j++) {
      var k = paths[i][j];
      if (cur && typeof cur === 'object' && k in cur) cur = cur[k]; else { ok = false; break; }
    }
    if (ok && cur !== undefined && cur !== null) return { path: paths[i], value: cur };
  }
  return null;
}
function asList(v) {
  if (Array.isArray(v)) return v.slice();
  if (v && typeof v === 'object') {
    return Object.keys(v).map(function (k) {
      var item = v[k];
      if (item && typeof item === 'object') { var o = Object.assign({}, item); if (o.id === undefined) o.id = k; if (o.name === undefined) o.name = k; return o; }
      return { id: k, name: String(item) };
    });
  }
  return [];
}
function norm(s) {
  return String(s === null || s === undefined ? '' : s).normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
}

/* ------------------------------------------------------- 3. formátovanie */
function fmtNum(v) { var n = num(v); return n === null ? '–' : (n === Math.floor(n) ? String(n) : String(Math.round(n * 100) / 100)); }
function fmtOdds(v) { var n = num(v); return n === null ? '–' : (n === Math.floor(n) ? n.toFixed(0) : n.toFixed(2)); }
function fmtDuration(v) {
  var n = num(v); if (n === null) return '–';
  var s = Math.round(n);
  if (s < 60) return s + ' s';
  if (s < 3600) return Math.floor(s / 60) + ' min ' + (s % 60) + ' s';
  return Math.floor(s / 3600) + ' h ' + Math.floor((s % 3600) / 60) + ' min';
}
function fmtSec(v) { var n = num(v); if (n === null) return '–'; return n < 60 ? (Math.round(n * 100) / 100) + ' s' : fmtDuration(n); }
function fmtBytes(v) {
  var n = num(v); if (n === null) return '–';
  var u = ['B', 'kB', 'MB', 'GB'], i = 0;
  while (n >= 1024 && i < u.length - 1) { n = n / 1024; i++; }
  return (i === 0 ? String(Math.round(n)) : n.toFixed(1)) + ' ' + u[i];
}
function fmtPct(v, digits) { var n = num(v); return n === null ? '–' : n.toFixed(digits === undefined ? 1 : digits).replace('.', ',') + ' %'; }
function fmtTs(ts) { var n = num(ts); if (!n) return '–'; try { return new Date(n * 1000).toLocaleString('sk-SK'); } catch (e) { return '–'; } }
function ago(ts, now) {
  var n = num(ts); if (!n) return '–';
  var d = (now || Date.now() / 1000) - n;
  if (d < 0) return 'teraz';
  if (d < 60) return 'pred ' + Math.max(0, Math.round(d)) + ' s';
  if (d < 3600) return 'pred ' + Math.round(d / 60) + ' min';
  if (d < 86400) return 'pred ' + Math.round(d / 3600) + ' h';
  return 'pred ' + Math.round(d / 86400) + ' d';
}
function agoText(ts) { var n = num(ts); return n ? ago(n) + ' (' + fmtTs(n) + ')' : '–'; }
function fraction(v) {
  if (v === null || v === undefined) return null;
  if (typeof v === 'number' || typeof v === 'string') {
    var n = num(v); if (n === null) return null;
    return n <= 1 ? { pct: n * 100 } : { count: n };
  }
  if (typeof v !== 'object') return null;
  var have = num(pick(v, ['have', 'covered', 'captured', 'with_detail', 'with_markets', 'present', 'count', 'done', 'numerator', 'value', 'n']));
  var total = num(pick(v, ['total', 'all', 'fixtures', 'expected', 'denominator', 'of', 'available']));
  var percent = num(pick(v, ['percent', 'pct']));
  if (percent !== null) return { pct: percent, have: have, total: total };
  var ratio = num(pick(v, ['ratio', 'fraction', 'coverage', 'share']));
  if (ratio !== null) return { pct: ratio * 100, have: have, total: total };
  if (have !== null && total) return { pct: (have / total) * 100, have: have, total: total };
  if (have !== null) return { count: have, total: total };
  return null;
}
function fmtFraction(v) {
  var f = fraction(v); if (!f) return '–';
  if (f.pct !== null && f.pct !== undefined) return fmtPct(f.pct, 1) + (f.have !== null && f.have !== undefined && f.total ? ' (' + f.have + '/' + f.total + ')' : '');
  return fmtNum(f.count) + (f.total ? ' / ' + f.total : '');
}
function fmtMetricValue(path, v) {
  var p = String(path || '').toLowerCase();
  if (num(v) === null && typeof v !== 'object') return String(v);
  if (/(coverage|ratio|share|percent)/.test(p) && typeof v === 'object') return fmtFraction(v);
  if (/(rss|memory|bytes|heap)/.test(p)) return fmtBytes(v);
  if (/(per_sec|rps)/.test(p)) return fmtNum(v) + '/s';
  if (/_ms(?:\.|$)/.test(p)) return fmtNum(v) + ' ms';
  if (/(?:^|[._])(?:age|duration|elapsed|seconds|interval)(?:[._]|$)|_sec(?:\.|$)/.test(p)) return fmtSec(v);
  return fmtNum(v);
}
/* ------------------------------------------------------- 4. bezpečné renderovanie hodnôt */
function renderValue(v, depth) {
  depth = depth || 0;
  if (v === null || v === undefined) return '<span class="meta">' + (v === null ? 'null' : '–') + '</span>';
  var t = typeof v;
  if (t === 'string') return v === '' ? '<span class="meta">(prázdne)</span>' : esc(v);
  if (t === 'number' || t === 'boolean' || t === 'bigint') return esc(String(v));
  if (Array.isArray(v)) {
    if (!v.length) return '<span class="meta">[]</span>';
    if (v.length <= MAX_ARRAY && v.every(function (x) { return x === null || typeof x !== 'object'; })) return esc(JSON.stringify(v));
    if (depth >= MAX_DEPTH) return '<span class="meta">pole (' + v.length + ' položiek) – hĺbka obmedzená</span>';
    var rows = v.slice(0, MAX_ARRAY).map(function (x, i) {
      return '<div class="kvrow"><div class="k">[' + i + ']</div><div class="v">' + renderValue(x, depth + 1) + '</div></div>';
    });
    if (v.length > MAX_ARRAY) rows.push('<div class="kvrow"><div class="k">…</div><div class="v"><span class="meta">ďalších ' + (v.length - MAX_ARRAY) + ' položiek (skrátené)</span></div></div>');
    return '<div class="kv">' + rows.join('') + '</div>';
  }
  var keys = Object.keys(v);
  if (!keys.length) return '<span class="meta">{}</span>';
  if (depth >= MAX_DEPTH) return '<span class="meta">objekt (' + keys.length + ' kľúčov) – hĺbka obmedzená</span>';
  var out = keys.slice(0, MAX_KEYS).map(function (k) {
    return '<div class="kvrow"><div class="k">' + esc(k) + '</div><div class="v">' + renderValue(v[k], depth + 1) + '</div></div>';
  });
  if (keys.length > MAX_KEYS) out.push('<div class="kvrow"><div class="k">…</div><div class="v"><span class="meta">ďalších ' + (keys.length - MAX_KEYS) + ' kľúčov (skrátené)</span></div></div>');
  return '<div class="kv">' + out.join('') + '</div>';
}
function kv(label, value) {
  /* Nikdy nevkladá HTML: všetky hodnoty idú cez renderValue (esc), aj keby začínali znakom '<'. */
  return '<div class="kvrow"><div class="k">' + esc(label) + '</div><div class="v">' + renderValue(value) + '</div></div>';
}
function hasReference(obj) {
  if (!obj || typeof obj !== 'object') return false;
  return !!(num(obj.reference_at) || obj.reference_source || obj.reference_raw);
}
function issueBuckets(issues) {
  /* Chyby = len polia typu invalid_… , error, fail, mismatch, missing, duplicate; channels/display_types/notes sú diagnostika. */
  var errors = [], neutral = [];
  flatten(issues).forEach(function (e) {
    var last = String(e.path || '').split('.').pop().toLowerCase();
    if (/^invalid/.test(last) || /error|fail|mismatch|missing|duplicate/.test(last)) errors.push(e);
    else neutral.push(e);
  });
  return { errors: errors, neutral: neutral };
}
function flatten(obj, prefix, out, depth) {
  out = out || []; depth = depth || 0;
  if (obj === null || obj === undefined) return out;
  if (typeof obj !== 'object') { out.push({ path: prefix || '', value: obj }); return out; }
  if (Array.isArray(obj)) {
    if (depth >= 4) { out.push({ path: (prefix || '') + '[]', value: 'pole (' + obj.length + ')' }); return out; }
    obj.slice(0, 8).forEach(function (x, i) { flatten(x, (prefix ? prefix + '.' : '') + i, out, depth + 1); });
    if (obj.length > 8) out.push({ path: (prefix || '') + '.…', value: 'ďalších ' + (obj.length - 8) });
    return out;
  }
  var keys = Object.keys(obj);
  if (depth >= 4) { out.push({ path: prefix || '', value: 'objekt (' + keys.length + ' kľúčov)' }); return out; }
  keys.forEach(function (k) { flatten(obj[k], prefix ? prefix + '.' + k : k, out, depth + 1); });
  return out;
}
function sigOf(obj) { return flatten(obj).slice(0, 80).map(function (e) { return e.path + '=' + String(e.value); }).join('|'); }
function safeUrl(v) {
  var u = String(v === null || v === undefined ? '' : v).trim();
  return /^https?:\/\//i.test(u) ? u : null;
}

/* ------------------------------------------------------- 5. keyed render + fokus */
function keyed(container, items, opts) {
  var store = container.__keyed || (container.__keyed = new Map());
  var seen = new Set();
  var nodes = [];
  for (var i = 0; i < items.length; i++) {
    var item = items[i];
    var k = String(opts.key(item));
    seen.add(k);
    var s = String(opts.sig(item));
    var entry = store.get(k);
    if (!entry || entry.sig !== s) {
      if (entry && entry.node.parentNode) entry.node.remove();
      entry = { sig: s, node: opts.build(item) };
      store.set(k, entry);
    }
    nodes.push(entry.node);
  }
  store.forEach(function (entry, k) {
    if (!seen.has(k)) { if (entry.node.parentNode === container) entry.node.remove(); store.delete(k); }
  });
  var ref = container.firstChild;
  for (var j = 0; j < nodes.length; j++) {
    var node = nodes[j];
    if (ref === node) { ref = node.nextSibling; continue; }
    container.insertBefore(node, ref);
  }
  return nodes.length;
}
function findFocusable(key) {
  var all = $$('[data-fkey]');
  for (var i = 0; i < all.length; i++) if (all[i].getAttribute('data-fkey') === key) return all[i];
  return null;
}
function withFocus(fn) {
  var before = document.activeElement;
  var key = before && before.getAttribute ? before.getAttribute('data-fkey') : null;
  fn();
  if (key && before && before !== document.body && !document.contains(before)) {
    var el = findFocusable(key);
    if (el) { try { el.focus({ preventScroll: true }); } catch (e) { el.focus(); } }
  }
}

/* ------------------------------------------------------- 6. API a notifikácie */
async function api(path, opts) {
  var o = Object.assign({ headers: {} }, opts || {});
  o.headers = Object.assign({ 'Accept': 'application/json' }, o.headers);
  var method = (o.method || 'GET').toUpperCase();
  if (o.body !== undefined && o.body !== null && typeof o.body !== 'string') {
    o.body = JSON.stringify(o.body);
    o.headers['Content-Type'] = 'application/json';
  }
  if (method !== 'GET' && method !== 'HEAD' && TOKEN) o.headers['X-Validation-Token'] = TOKEN;
  var res;
  try { res = await fetch(path, o); }
  catch (e) { throw new Error('Sieťová chyba: ' + ((e && e.message) || e)); }
  var text = await res.text();
  var data = null;
  if (text) { try { data = JSON.parse(text); } catch (e) { data = null; } }
  if (!res.ok) {
    var msg = data && (data.error || data.message);
    if (!msg && data && data.errors) msg = JSON.stringify(data.errors);
    var err = new Error(typeof msg === 'string' && msg ? msg : 'HTTP ' + res.status);
    err.status = res.status; err.data = data;
    throw err;
  }
  return data === null ? {} : data;
}
function toast(text, kind) {
  var el = $('#toast'); if (!el) return;
  el.textContent = String(text);
  el.className = kind === 'bad' ? 'bad' : (kind === 'ok' ? 'ok' : '');
  el.hidden = false;
  clearTimeout(el.__t);
  el.__t = setTimeout(function () { el.hidden = true; }, kind === 'bad' ? 8000 : 4000);
}

/* ------------------------------------------------------- 7. stav aplikácie */
var S = {
  state: null, stateAt: 0, revision: null,
  view: 'zapasy',
  filter: { q: '', mode: '', sport: '', category: '', tournament: '', completeness: '', sort: 'updated' },
  filterShown: MATCH_PAGE,
  selected: null,
  bundle: null, bundleAt: 0, bundleLoading: false, bundlePending: null, bundleSig: '',
  markets: { offset: 0, limit: 80, q: '', status: '', normalized: '', group: 'none', items: [], total: 0, loading: false, error: null, requestSig: '' },
  expanded: new Set(),
  marks: new Map(), markSource: '',
  changes: [], changesSource: '',
  memory: new Map(),
  raw: { kind: 'raw', lines: [], hits: [], hitSet: new Set(), hit: -1, curLine: -1, forFid: null, kindKey: '' },
  runs: new Map(), runId: null, runData: null, runError: null,
  tests: new Map(),
  results: { run_id: '', errors_only: false, q: '', severity: '', type: '', items: [], loaded: false, loading: false, error: null, page: 0, pageSize: 100 },
  compare: { fid: null, data: null, at: 0, loading: false, error: null, page: 0, pageSize: 50 },
  metricsSig: '', runsCompare: { ids: [], data: null, loading: false, error: null },
  browser: { dirty: new Set(), sig: '', tabsSig: '', covSig: '', issuesSig: '', note: '', noteBad: false, pairNote: null },
  poll: { timer: null, interval: 2000, lastError: null, failures: 0, busy: false },
  catalogSig: '', catalogOpen: new Set(), catalogScroll: 0
};

function loadPrefs() {
  var raw = null;
  try { raw = localStorage.getItem(STORAGE_KEY); } catch (e) { raw = null; }
  if (!raw) return;
  var p = null;
  try { p = JSON.parse(raw); } catch (e) { p = null; }
  if (!p || typeof p !== 'object') return;
  if (num(p.poll) !== null && num(p.poll) >= 0) S.poll.interval = clampInt(p.poll, 0, 60000, 2000);
  if (p.sizes && typeof p.sizes === 'object') {
    if (num(p.sizes.market) !== null) S.markets.limit = clampInt(p.sizes.market, 1, 200, 80);
    if (num(p.sizes.results) !== null) S.results.pageSize = clampInt(p.sizes.results, 10, 500, 100);
    if (num(p.sizes.compare) !== null) S.compare.pageSize = clampInt(p.sizes.compare, 5, 200, 50);
  }
  if (Array.isArray(p.tests)) {
    p.tests.forEach(function (pair) {
      if (Array.isArray(pair) && typeof pair[0] === 'string' && pair[1] && typeof pair[1] === 'object') S.tests.set(pair[0], normalizeCfg(pair[0], pair[1]));
    });
  }
}
function savePrefs() {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify({
      poll: S.poll.interval,
      sizes: { market: S.markets.limit, results: S.results.pageSize, compare: S.compare.pageSize },
      tests: Array.from(S.tests.entries())
    }));
  } catch (e) { /* úložisko nemusí byť dostupné – panel funguje ďalej */ }
}
/* ------------------------------------------------------- 8. obnova a routovanie */
function applyPollInterval(ms) {
  S.poll.interval = ms;
  clearInterval(S.poll.timer);
  S.poll.timer = null;
  if (ms > 0) S.poll.timer = setInterval(function () { pollState(false); }, ms);
  savePrefs();
  renderStatusBar();
}
async function pollState(force) {
  if (S.poll.busy) return;
  S.poll.busy = true;
  try {
    var st = await api('/api/state');
    S.poll.failures = 0; S.poll.lastError = null;
    var rev = st ? st.revision : null;
    var changed = force || S.revision === null || rev !== S.revision;
    S.state = st || {};
    S.stateAt = Date.now() / 1000;
    S.revision = rev;
    if (changed) renderAll();
    refreshActiveRun();
    updateAges();
  } catch (e) {
    S.poll.failures++;
    S.poll.lastError = e.message;
    renderStatusBar();
  } finally {
    S.poll.busy = false;
  }
}
function updateAges() {
  var now = Date.now() / 1000;
  $$('[data-ts]').forEach(function (el) {
    var ts = Number(el.getAttribute('data-ts'));
    if (!ts) return;
    el.textContent = (el.getAttribute('data-ts-prefix') || '') + ago(ts, now);
  });
}
var VIEWS = ['zapasy', 'browser', 'tests', 'vysledky', 'metriky'];
function setView(v, keepHash) {
  if (VIEWS.indexOf(v) < 0) v = 'zapasy';
  S.view = v;
  VIEWS.forEach(function (name) { var el = $('#view-' + name); if (el) el.hidden = (name !== v); });
  $$('#nav button').forEach(function (b) { b.classList.toggle('on', b.getAttribute('data-view') === v); });
  if (!keepHash) { try { history.replaceState(null, '', '#' + v); } catch (e) { /* staršie prehliadače */ } }
  if (v === 'zapasy' && S.matchesDirty) { S.matchesDirty = false; renderMatches(); renderCatalog(); }
  if (v === 'browser') renderBrowser();
  if (v === 'tests') { renderTests(); renderRunsList(); renderActiveRun(); }
  if (v === 'vysledky' && !S.results.loaded && !S.results.loading) loadResults();
  if (v === 'metriky') renderMetrics();
}
function renderAll() {
  withFocus(function () {
    renderStatusBar();
    renderFilterOptions();
    renderMatches();
    renderCatalog();
    renderTests();
    renderRunsList();
    renderActiveRun();
    renderResultsRunOptions();
    renderMetrics();
    renderBrowser();
    if (S.view === 'vysledky') renderResults();
  });
  refreshDetailFromSummary();
}

/* ------------------------------------------------------- 9. stavový riadok */
function matches() { return (S.state && Array.isArray(S.state.matches)) ? S.state.matches : []; }
function runs() {
  var list = (S.state && Array.isArray(S.state.runs)) ? S.state.runs.slice() : [];
  list.sort(function (a, b) {
    var as = num(pick(a, ['started_at', 'started', 'created_at'])) || 0;
    var bs = num(pick(b, ['started_at', 'started', 'created_at'])) || 0;
    return bs - as;
  });
  return list;
}
function connInfo(state) {
  var c = state ? state.connection : null;
  var details = [], kind = 'mut', text = 'pripojenie: –', bad = false, warn = false, offline = false;
  if (c && typeof c === 'object') {
    Object.keys(c).forEach(function (k) {
      var v = c[k];
      var s = typeof v === 'string' ? v.toUpperCase() : '';
      if (/DISCONNECT|DROPPED|LOST|CLOSED|ERROR|FAILED|REFUSED|BLOCKED/.test(s)) bad = true;
      else if (/OFFLINE/.test(s)) offline = true;
      else if (/STALE|RECONNECT|PAUSE|RETRY|DEGRADED/.test(s)) warn = true;
      if (k === 'connected' && v === false) bad = true;
      if (k === 'ok' && v === false) bad = true;
      if (k === 'disconnected' && v === true) bad = true;
      if (v !== null && v !== undefined && typeof v !== 'object') details.push(k + ': ' + v);
    });
    kind = bad ? 'bad' : (warn ? 'warn' : (offline ? 'mut' : 'ok'));
    text = 'pripojenie: ' + (bad ? 'odpojené' : (warn ? 'nestabilné' : (offline ? 'offline (lokálne dáta)' : 'ok')));
  } else if (state) {
    kind = 'mut';
    offline = state.mode === 'OFFLINE';
    text = 'pripojenie: ' + (offline ? 'offline (lokálne dáta)' : 'neznámy stav');
  }
  if (state && String(state.mode || '').toUpperCase() === 'BROWSER') {
    /* Zdroj BROWSER: dáta pochádzajú z vlastných kariet rozšírenia, nie z priameho klienta panelu. */
    if (state.browser && state.browser.state === 'STOPPED') {
      return { kind: 'mut', text: 'zdroj: BROWSER · zastavené', details: details, offline: false, bad: false };
    }
    if (kind === 'mut') kind = 'info';
    text = 'zdroj: BROWSER (vlastné karty rozšírenia)';
  }
  return { kind: kind, text: text, details: details, offline: offline, bad: bad };
}
function wsInfo(state) {
  var c = state ? state.connection : null;
  var v = c && (c.ws || c.websocket || c.live_ws || c.live);
  if (v && typeof v === 'object') {
    var st = pick(v, ['status', 'state', 'connection', 'ws']);
    if (st) return String(st);
    if (v.connected === true) return 'connected';
    if (v.connected === false) return 'disconnected';
  } else if (typeof v === 'string') return v;
  var at = 0;
  matches().forEach(function (m) { var t = num(m.ws_at); if (t && t > at) at = t; });
  return at ? 'dáta ' + ago(at) : '–';
}
function renderStatusBar() {
  var state = S.state || {};
  var mode = state.mode || '–';
  var mp = $('#mode-pill');
  mp.textContent = 'Režim: ' + mode;
  mp.className = 'pill ' + (mode === 'LIVE' ? 'bad' : (mode === 'BROWSER' ? 'info' : 'mut'));
  var conn = connInfo(state);
  var cp = $('#conn-pill');
  cp.textContent = conn.text;
  cp.className = 'pill ' + conn.kind;
  cp.title = conn.details.join(' · ');
  $('#revision').textContent = 'revízia ' + (state.revision === undefined || state.revision === null ? '–' : state.revision);
  var lu = $('#last-update');
  lu.setAttribute('data-ts', S.stateAt ? String(S.stateAt) : '');
  lu.setAttribute('data-ts-prefix', 'aktualizované ');
  lu.textContent = 'aktualizované ' + (S.stateAt ? ago(S.stateAt) : '–');
  $('#ws-pill').textContent = 'WS: ' + wsInfo(state);
  var banner = $('#conn-banner');
  var lines = [];
  var c = state.connection && typeof state.connection === 'object' ? state.connection : null;
  var message = c ? pick(c, ['message', 'note', 'reason', 'detail']) : null;
  if (conn.bad) lines.push('Odpojené od zdroja – dáta sa neobnovujú' + (conn.details.length ? ' (' + conn.details.join(', ') + ')' : ''));
  else if (conn.kind === 'warn') lines.push('Nestabilné pripojenie: ' + conn.details.join(', '));
  else if (conn.offline) lines.push(typeof message === 'string' && message ? message : 'OFFLINE režim – dáta pochádzajú z lokálnych záznamov (HAR), žiadne online spojenie nebeží.');
  if (S.poll.lastError) lines.push('Obnova stavu zlyhala (' + S.poll.failures + '× za sebou): ' + S.poll.lastError);
  if (S.poll.interval === 0) lines.push('Automatická obnova je vypnutá.');
  if (lines.length) {
    banner.hidden = false;
    banner.className = 'banner ' + (conn.bad || S.poll.lastError ? 'bad' : (conn.kind === 'warn' ? 'warn' : ''));
    banner.textContent = lines.join(' · ');
  } else {
    banner.hidden = true;
  }
  var all = matches();
  var live = 0, stale = 0, refs = 0, refsKnown = false;
  all.forEach(function (m) {
    if (matchMode(m) === 'LIVE') live++;
    if (m.stale) stale++;
    if ('reference_at' in m || 'reference_source' in m || 'reference_raw' in m) { refsKnown = true; }
    if (hasReference(m)) refs++;
  });
  $('#match-total').textContent = all.length ? ('spolu ' + all.length + ' · LIVE ' + live + ' · stale ' + stale + (refsKnown ? ' · s referenciou ' + refs : '')) : '–';
  renderBrowserChrome();
}

/* ------------------------------------------------------- 10. filtre zápasov */
function matchMode(m) {
  var fx = m.fixture || {};
  var kind = String(fx.kind || m.kind || '').toUpperCase();
  if (kind === 'LIVE') return 'LIVE';
  if (kind) return 'PREMATCH';
  return '';
}
function matchTitle(m) {
  var fx = m.fixture || {};
  var parts = (fx.participants || []).filter(function (p) { return p && p.name; });
  var home = null, away = null;
  parts.forEach(function (p) {
    var t = String(p.type || '').toUpperCase();
    if (t === 'HOME') home = p.name;
    if (t === 'AWAY') away = p.name;
  });
  if (home && away) return home + ' – ' + away;
  if (fx.name) return fx.name;
  if (parts.length) return parts.map(function (p) { return p.name; }).join(' – ');
  return String(m.id);
}
function matchSearchText(m) {
  var fx = m.fixture || {};
  var parts = [m.id, fx.id, fx.name, fx.sport_seo, m.sport_name, m.league, m.category_name, m.tournament_name, m.tournament];
  (fx.participants || []).forEach(function (p) { if (p && p.name) parts.push(p.name); });
  return norm(parts.filter(Boolean).join(' '));
}
function visibleMatches() {
  var f = S.filter, q = norm(String(f.q || '').trim()), out = [];
  matches().forEach(function (m) {
    if (f.mode && matchMode(m) !== f.mode) return;
    var fx = m.fixture || {};
    if (f.sport && String(fx.sport_id || m.sport_id || '') !== f.sport) return;
    if (f.category && String(fx.category_id || m.category_id || '') !== f.category) return;
    if (f.tournament && String(fx.tournament_id || m.tournament_id || '') !== f.tournament) return;
    if (f.completeness === 'detail' && !num(m.detail_at)) return;
    if (f.completeness === 'overview' && !num(m.overview_at)) return;
    if (f.completeness === 'full' && !m.complete_detail) return;
    if (f.completeness === 'none' && (num(m.detail_at) || num(m.overview_at))) return;
    if (f.completeness === 'reference' && !hasReference(m)) return;
    if (f.completeness === 'stale' && !m.stale) return;
    if (q && matchSearchText(m).indexOf(q) < 0) return;
    out.push(m);
  });
  var sort = f.sort;
  out.sort(function (a, b) {
    var ax = a.fixture || {}, bx = b.fixture || {};
    var an = norm(ax.name || a.id), bn = norm(bx.name || b.id);
    if (sort === 'name') return an < bn ? -1 : (an > bn ? 1 : 0);
    if (sort === 'start') {
      var as = num(ax.start_ms), bs = num(bx.start_ms);
      if (as === null && bs === null) return 0;
      if (as === null) return 1;
      if (bs === null) return -1;
      return as - bs;
    }
    if (sort === 'markets') return (num(b.market_count) || 0) - (num(a.market_count) || 0);
    if (sort === 'stale') return (b.stale ? 1 : 0) - (a.stale ? 1 : 0);
    var au = num(a.ws_at) || num(a.detail_at) || num(a.overview_at) || 0;
    var bu = num(b.ws_at) || num(b.detail_at) || num(b.overview_at) || 0;
    return bu - au;
  });
  return out;
}
function matchSig(m) {
  var fx = m.fixture || {};
  return [m.id, matchTitle(m), fx.kind, fx.status, fx.start_ms, m.sport_name, m.league, m.category_name,
    m.market_count, m.outcome_count, m.detail_at, m.overview_at, m.ws_at, m.source,
    m.complete_detail ? 1 : 0, m.stale ? 1 : 0, hasReference(m) ? 1 : 0, m.reference_at, m.reference_source,
    m.issues ? sigOf(m.issues) : '', m.id === S.selected ? 1 : 0].join('|');
}
function buildMatchRow(m) {
  var fx = m.fixture || {};
  var mode = matchMode(m);
  var link = safeUrl(m.link || fx.link);
  var chips = [];
  if (m.stale) chips.push('<span class="pill warn">stale</span>');
  if (hasReference(m)) chips.push('<span class="pill info">ref: ' + esc(m.reference_source || 'zdroj ?') + (num(m.reference_at) ? '' : ' · čas neznámy') + '</span>');
  if (m.complete_detail) chips.push('<span class="pill ok">kompletný detail</span>');
  else if (num(m.detail_at)) chips.push('<span class="pill mut">čiastočný detail</span>');
  var extra = (fx.extra && typeof fx.extra === 'object') ? fx.extra : {};
  var score = pick(extra, ['score', 'scoreText', 'currentScore']);
  if (score !== undefined && score !== null) chips.push('<span class="chip">' + esc(typeof score === 'object' ? JSON.stringify(score) : score) + '</span>');
  var start = num(fx.start_ms);
  var ageRef = num(m.ws_at) || num(m.detail_at) || num(m.overview_at);
  var row = document.createElement('div');
  row.className = 'match-row' + (m.id === S.selected ? ' sel' : '');
  row.setAttribute('data-fid', String(m.id));
  row.setAttribute('role', 'listitem');
  row.innerHTML =
    '<button type="button" class="pick" data-fid="' + esc(m.id) + '" data-fkey="pick:' + esc(m.id) + '" aria-pressed="' + (m.id === S.selected ? 'true' : 'false') + '">' + esc(matchTitle(m)) + '</button>' +
    '<div class="meta">' +
      '<span class="pill mut">' + esc(mode === 'LIVE' ? 'LIVE' : (mode === 'PREMATCH' ? 'PRE-MATCH' : 'REŽIM ?')) + '</span>' +
      '<span>' + esc([m.sport_name, m.league, m.category_name].filter(Boolean).join(' · ') || '—') + '</span>' +
      (start ? '<span>štart ' + esc(fmtTs(start / 1000)) + '</span>' : '') +
      (fx.status ? '<span>stav: ' + esc(fx.status) + '</span>' : '') +
      '<span>trhy ' + esc(m.market_count === undefined || m.market_count === null ? '–' : m.market_count) + ' · výsledky ' + esc(m.outcome_count === undefined || m.outcome_count === null ? '–' : m.outcome_count) + '</span>' +
      (ageRef ? '<span>dáta <span data-ts="' + esc(String(ageRef)) + '">' + esc(ago(ageRef)) + '</span></span>' : '<span class="meta">bez dát</span>') +
      (m.source ? '<span class="chip">' + esc(m.source) + '</span>' : '') +
      '<span class="chip" title="ID zápasu">' + esc(m.id) + '</span>' +
      chips.join('') +
      (link ? ' <a class="ext" href="' + esc(link) + '" target="_blank" rel="noopener" data-fkey="ext:' + esc(m.id) + '">Fortuna ↗</a>' : '') +
    '</div>';
  return row;
}
function renderMatches() {
  if (S.view !== 'zapasy') { S.matchesDirty = true; return; }
  var list = visibleMatches();
  var shown = list.slice(0, S.filterShown);
  var el = $('#match-list');
  el.setAttribute('aria-busy', 'false');
  keyed(el, shown, { key: function (m) { return m.id; }, sig: matchSig, build: buildMatchRow });
  var more = $('#match-more');
  if (more) { more.remove(); more = null; }
  if (list.length > shown.length) {
    more = document.createElement('div');
    more.className = 'toolbar';
    more.id = 'match-more';
    more.innerHTML = '<span class="meta">Zobrazených ' + shown.length + ' z ' + list.length + ' (skrátené, nie je to celý zoznam)</span>' +
      '<button type="button" class="btn" id="match-more-btn">Zobraziť ďalších ' + MATCH_PAGE + '</button>';
    el.parentNode.insertBefore(more, el.nextSibling);
  }
  var activeFilters = !!(S.filter.q || S.filter.mode || S.filter.sport || S.filter.category || S.filter.tournament || S.filter.completeness);
  $('#match-count').textContent = 'Zobrazené ' + Math.min(shown.length, list.length) + ' z ' + list.length + ' (celkovo ' + matches().length + (activeFilters ? ', filtre aktívne' : '') + ')';
  $('#match-empty').hidden = list.length !== 0;
}
function updateSelectionClasses() {
  $$('#match-list .match-row').forEach(function (row) {
    var on = row.getAttribute('data-fid') === S.selected;
    row.classList.toggle('sel', on);
    var b = row.querySelector('.pick');
    if (b) b.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
}
/* ------------------------------------------------------- 11. katalóg a filtre podľa štruktúry */
function idNamePairs() {
  var sports = new Map(), categories = new Map(), tournaments = new Map();
  var cat = (S.state && S.state.catalog) || null;
  function walkSport(node, parentId) {
    var sid = node.id === undefined || node.id === null ? null : String(node.id);
    if (sid && !sports.has(sid)) sports.set(sid, node.name || (parentId ? parentId + ' / ' + sid : sid));
    asList(pick(node, ['categories', 'category'])).forEach(function (c) {
      var cid = c.id === undefined || c.id === null ? null : String(c.id);
      if (cid && !categories.has(cid)) categories.set(cid, c.name || cid);
      asList(pick(c, ['tournaments', 'tournament', 'leagues'])).forEach(function (t) {
        var tid = t.id === undefined || t.id === null ? null : String(t.id);
        if (tid && !tournaments.has(tid)) tournaments.set(tid, t.name || tid);
      });
    });
    asList(pick(node, ['tournaments', 'tournament'])).forEach(function (t) {
      var tid = t.id === undefined || t.id === null ? null : String(t.id);
      if (tid && !tournaments.has(tid)) tournaments.set(tid, t.name || tid);
    });
  }
  asList(cat ? pick(cat, ['sports', 'sport', 'disciplines']) : null).forEach(function (s) { walkSport(s, null); });
  matches().forEach(function (m) {
    var fx = m.fixture || {};
    if (fx.sport_id && !sports.has(String(fx.sport_id))) sports.set(String(fx.sport_id), m.sport_name || String(fx.sport_id));
    if (fx.category_id && !categories.has(String(fx.category_id))) categories.set(String(fx.category_id), m.category_name || String(fx.category_id));
    if (fx.tournament_id && !tournaments.has(String(fx.tournament_id))) tournaments.set(String(fx.tournament_id), m.tournament_name || m.league || String(fx.tournament_id));
  });
  return { sports: sports, categories: categories, tournaments: tournaments };
}
function fillSelect(sel, entries, current, allLabel) {
  if (!sel) return;
  var html = '<option value="">' + esc(allLabel) + '</option>';
  entries.forEach(function (pair) { html += '<option value="' + esc(pair[0]) + '">' + esc(pair[1]) + ' (' + esc(pair[0]) + ')</option>'; });
  var sig = html;
  if (sel.__sig !== sig) { sel.innerHTML = html; sel.__sig = sig; }
  var has = entries.some(function (pair) { return pair[0] === current; });
  sel.value = has ? current : '';
  return sel.value;
}
function renderFilterOptions() {
  var pairs = idNamePairs();
  var arr = function (map) { return Array.from(map.entries()).sort(function (a, b) { return String(a[1]).localeCompare(String(b[1]), 'sk'); }); };
  var s = fillSelect($('#filter-sport'), arr(pairs.sports), S.filter.sport, 'všetky športy');
  S.filter.sport = s || '';
  var c = fillSelect($('#filter-category'), arr(pairs.categories), S.filter.category, 'všetky kategórie');
  S.filter.category = c || '';
  var t = fillSelect($('#filter-tournament'), arr(pairs.tournaments), S.filter.tournament, 'všetky turnaje');
  S.filter.tournament = t || '';
}
function nodeCount(node) {
  var declared = num(pick(node, ['declared_fixtures', 'fixtures_count', 'match_count', 'matches_count', 'fixture_count']));
  if (declared === null) {
    var pm = num(node.fixtures_count_prematch), lv = num(node.fixtures_count_live);
    if (pm !== null || lv !== null) declared = (pm === null ? 0 : pm) + (lv === null ? 0 : lv);
  }
  if (declared !== null) return declared;
  var f = node.fixtures;
  if (Array.isArray(f)) return f.length;
  if (f && typeof f === 'object') return Object.keys(f).length;
  return null;
}
function nodeKey(node) { return node.id === undefined || node.id === null ? null : String(node.id); }
function catalogCounts() {
  var bySport = new Map(), byCategory = new Map(), byTournament = new Map();
  matches().forEach(function (m) {
    var fx = m.fixture || {};
    if (fx.sport_id) bySport.set(String(fx.sport_id), (bySport.get(String(fx.sport_id)) || 0) + 1);
    if (fx.category_id) byCategory.set(String(fx.category_id), (byCategory.get(String(fx.category_id)) || 0) + 1);
    if (fx.tournament_id) byTournament.set(String(fx.tournament_id), (byTournament.get(String(fx.tournament_id)) || 0) + 1);
  });
  return { sport: bySport, category: byCategory, tournament: byTournament };
}
function fmtNodeCounts(kind, id, node, counts) {
  var declared = nodeCount(node);
  var captured = num(pick(node, ['recorded_fixtures', 'matches_captured', 'captured_fixtures']));
  if (captured === null) captured = (counts[kind] && id) ? (counts[kind].get(id) || 0) : 0;
  var parts = ['zachytené ' + captured];
  if (declared !== null) parts.push('v štruktúre ' + declared);
  var withMarkets = num(pick(node, ['fixtures_with_markets']));
  if (withMarkets !== null) parts.push('s trhmi ' + withMarkets);
  var markets = num(pick(node, ['markets']));
  if (markets !== null) parts.push('trhov ' + markets);
  var notFound = num(pick(node, ['not_found', 'load_errors']));
  if (notFound !== null && notFound > 0) parts.push('nenájdené ' + notFound);
  if (declared === null && captured === 0) parts.push('bez zachytených zápasov');
  return parts.join(' / ');
}
function catalogTree(cat) {
  var sports = asList(pick(cat, ['sports', 'sport', 'disciplines']));
  var nested = sports.some(function (s) { return asList(pick(s, ['categories', 'category'])).length || asList(pick(s, ['tournaments', 'tournament'])).length; });
  if (nested) {
    return sports.map(function (s) {
      var kids = asList(pick(s, ['categories', 'category'])).map(function (c) {
        return { node: c, kind: 'category', children: asList(pick(c, ['tournaments', 'tournament', 'leagues'])).map(function (t) { return { node: t, kind: 'tournament', children: [] }; }) };
      });
      asList(pick(s, ['tournaments', 'tournament'])).forEach(function (t) { kids.push({ node: t, kind: 'tournament', children: [] }); });
      return { node: s, kind: 'sport', children: kids };
    });
  }
  var bySport = new Map();
  sports.forEach(function (s) { bySport.set(String(s.id), { node: s, kind: 'sport', children: [], cats: new Map() }); });
  var tournaments = asList(pick(cat, ['tournaments', 'tournament'])).map(function (t) {
    return { node: t, sid: t.sport_id === undefined || t.sport_id === null ? null : String(t.sport_id), cid: t.category_id === undefined || t.category_id === null ? null : String(t.category_id) };
  });
  asList(pick(cat, ['categories', 'category'])).forEach(function (c) {
    var cid = c.id === undefined || c.id === null ? '' : String(c.id);
    var sid = c.sport_id === undefined || c.sport_id === null ? null : String(c.sport_id);
    if (sid === null) {
      var owner = null;
      tournaments.forEach(function (t) { if (t.cid === cid && t.sid) owner = t.sid; });
      sid = owner;
    }
    if (!sid || !bySport.has(sid)) return;
    var parent = bySport.get(sid);
    var entry = { node: c, kind: 'category', children: [] };
    parent.children.push(entry);
    parent.cats.set(cid, entry);
  });
  tournaments.forEach(function (t) {
    var parent = t.sid ? bySport.get(t.sid) : null;
    var holder = parent && t.cid ? parent.cats.get(t.cid) : null;
    var entry = { node: t.node, kind: 'tournament', children: [] };
    if (holder) holder.children.push(entry);
    else if (parent) parent.children.push(entry);
  });
  return Array.from(bySport.values());
}
function catalogNodeHtml(entry, counts, depth) {
  var node = entry.node || {};
  var kind = entry.kind;
  var id = node.id === undefined || node.id === null ? '' : String(node.id);
  var key = kind + ':' + id + ':' + depth;
  var label = esc(node.name || id || '(bez názvu)');
  var countText = esc(fmtNodeCounts(kind, id, node, counts));
  var active = (kind === 'sport' && S.filter.sport === id) || (kind === 'category' && S.filter.category === id) || (kind === 'tournament' && S.filter.tournament === id);
  var children = entry.children || [];
  if (!children.length) {
    return '<li><button type="button" class="node-btn' + (active ? ' sel' : '') + '" data-kind="' + esc(kind) + '" data-id="' + esc(id) + '">' + label + ' <span class="counts">' + countText + '</span></button></li>';
  }
  var open = S.catalogOpen.has(key) || active || (kind === 'sport' && !!S.filter.sport && S.filter.sport === id);
  var filterBtn = kind === 'tournament' ? '' : '<div class="row" style="margin:2px 0 4px 6px"><button type="button" class="btn" data-kind="' + esc(kind) + '" data-id="' + esc(id) + '">Filtrovať ' + esc(kind === 'sport' ? 'šport' : 'kategóriu') + '</button></div>';
  return '<li><details data-ckey="' + esc(key) + '"' + (open ? ' open' : '') + '><summary>' + label + ' <span class="counts">' + countText + '</span></summary>' + filterBtn +
    '<ul>' + children.map(function (c) { return catalogNodeHtml(c, counts, depth + 1); }).join('') + '</ul></details></li>';
}
function renderCatalog() {
  var tree = $('#catalog-tree');
  if (!tree) return;
  var cat = (S.state && S.state.catalog) || null;
  var sig = cat ? JSON.stringify([sigOf(cat), matches().length, S.filter.sport, S.filter.category, S.filter.tournament]) : 'bez katalógu';
  var scope = $('#catalog-scope');
  var countsLine = $('#catalog-counts');
  var all = matches();
  countsLine.textContent = all.length ? '(' + all.length + ' zachytených zápasov)' : '(žiadne zachytené zápasy)';
  var scopeParts = [];
  var scopeSrc = cat ? pick(cat, ['scope', 'coverage', 'evidence', 'source', 'captured_at', 'note']) : null;
  if (scopeSrc && typeof scopeSrc === 'object') {
    Object.keys(scopeSrc).slice(0, 12).forEach(function (k) {
      var v = scopeSrc[k];
      if (v === null || v === undefined || typeof v === 'object') return;
      scopeParts.push(k + ': ' + v);
    });
    if (Object.keys(scopeSrc).length > 12) scopeParts.push('…');
  } else if (typeof scopeSrc === 'string') scopeParts.push(scopeSrc);
  if (cat) {
    var totals = pick(cat, ['totals', 'counts']);
    if (totals && typeof totals === 'object') {
      Object.keys(totals).slice(0, 8).forEach(function (k) { var v = totals[k]; if (v === null || typeof v === 'object') return; scopeParts.push(k + ': ' + v); });
    }
  }
  scope.textContent = scopeParts.length ? ('Rozsah: ' + scopeParts.join(' · ')) : ('Rozsah: ' + (cat ? 'katalóg bez scope metadát (nezachytené univerzum sa nedopĺňa)' : 'katalóg sa nenačítal'));
  if (sig === S.catalogSig) return;
  S.catalogSig = sig;
  var scrollTop = tree.scrollTop;
  var nodes = cat ? catalogTree(cat) : [];
  var counts = catalogCounts();
  if (!nodes.length) {
    tree.innerHTML = '<p class="meta">Katalóg neobsahuje štruktúru športov.' + (cat ? ' Zobrazujem raw:' : '') + '</p>' + (cat ? renderValue(cat) : '');
    tree.scrollTop = scrollTop;
    return;
  }
  tree.innerHTML = '<ul>' + nodes.map(function (n) { return catalogNodeHtml(n, counts, 0); }).join('') + '</ul>';
  tree.scrollTop = scrollTop;
}

/* ------------------------------------------------------- 12. výber zápasu a detail */
function summaryFor(fid) {
  if (fid === null || fid === undefined) return null;
  var all = matches();
  for (var i = 0; i < all.length; i++) if (String(all[i].id) === String(fid)) return all[i];
  return null;
}
function selectFixture(fid) {
  if (fid === null || fid === undefined) return;
  var changed = String(S.selected) !== String(fid);
  S.selected = String(fid);
  if (changed) {
    S.markets.offset = 0;
    S.expanded = new Set();
    S.compare = { fid: null, data: null, at: 0, loading: false, error: null, page: 0, pageSize: S.compare.pageSize };
    var panel = $('#compare-panel'); if (panel) panel.hidden = true;
    var ref = $('#reference-result'); if (ref) ref.textContent = '–';
    var ev = $('#reference-evidence'); if (ev) ev.innerHTML = '';
  }
  updateSelectionClasses();
  renderDetail();
  loadBundle(S.selected);
}
function prepareBundle(b) {
  if (!b || typeof b !== 'object') return { id: S.selected, markets: [] };
  b.__byId = new Map();
  (b.markets || []).forEach(function (m) { if (m && m.id !== undefined) b.__byId.set(String(m.id), m); });
  b.__norm = normMap(b.normalization);
  b.__rawById = null;
  b.__rawCache = {};
  return b;
}
function normMap(raw) {
  var out = new Map();
  if (!raw || typeof raw !== 'object') return null;
  function add(mid, v) {
    if (mid === null || mid === undefined) return;
    out.set(String(mid), (v && typeof v === 'object') ? Object.assign({}, v) : { normalized: !!v });
  }
  if (Array.isArray(raw)) {
    raw.forEach(function (it) { if (it && typeof it === 'object') add(it.market_id !== undefined ? it.market_id : it.id, it); });
    return out.size ? out : null;
  }
  var nested = raw.markets;
  if (nested && typeof nested === 'object' && !Array.isArray(nested)) Object.keys(nested).forEach(function (k) { add(k, nested[k]); });
  Object.keys(raw).forEach(function (k) { if (k !== 'markets' && k !== 'diagnostics') add(k, raw[k]); });
  return out.size ? out : null;
}
function normInfo(mid) {
  var b = S.bundle;
  return (b && b.id === S.selected && b.__norm) ? (b.__norm.get(String(mid)) || null) : null;
}
function serverChanges(b) {
  var raw = b ? b.changes : null;
  if (!Array.isArray(raw) || !raw.length) return [];
  return raw.slice(0, 500).map(function (c) {
    if (!c || typeof c !== 'object') return { type: String(c), raw: c };
    return {
      type: String(pick(c, ['type', 'kind', 'change', 'event']) || 'ZMENA').toUpperCase(),
      market_id: pick(c, ['market_id', 'marketId', 'market']),
      outcome_id: pick(c, ['outcome_id', 'outcomeId', 'outcome']),
      old_odds: num(pick(c, ['old_odds', 'oldOdds', 'previous_odds', 'previousOdds', 'from', 'before'])),
      new_odds: num(pick(c, ['new_odds', 'newOdds', 'odds', 'to', 'after'])),
      name: pick(c, ['name', 'market_name', 'outcome_name', 'label']),
      old_status: pick(c, ['old_status', 'oldStatus', 'previous_status']),
      new_status: pick(c, ['new_status', 'newStatus', 'status']),
      reason: pick(c, ['reason', 'field']),
      at: num(pick(c, ['at', 'timestamp', 'received_at', 'time'])),
      raw: c
    };
  });
}
function clientDiff(b) {
  var fid = String(b.id);
  var cur = { markets: new Map(), at: Date.now() / 1000 };
  (b.markets || []).forEach(function (m) {
    var odds = new Map();
    (m.outcomes || []).forEach(function (x) { odds.set(String(x.id), { odds: num(x.odds), type: x.display_type === undefined ? null : String(x.display_type), name: x.name }); });
    cur.markets.set(String(m.id), { odds: odds, name: m.name, type: m.market_type_id });
  });
  var prev = S.memory.get(fid);
  var out = [];
  if (prev) {
    cur.markets.forEach(function (m, mid) {
      var p = prev.markets.get(mid);
      if (!p) { out.push({ type: 'NEW_MARKET', market_id: mid, name: m.name }); return; }
      m.odds.forEach(function (o, oid) {
        var po = p.odds.get(oid);
        if (!po) { out.push({ type: 'NEW_OUTCOME', market_id: mid, outcome_id: oid, new_odds: o.odds, name: o.name }); return; }
        if (po.odds !== o.odds && o.odds !== null && po.odds !== null) out.push({ type: o.odds > po.odds ? 'PRICE_UP' : 'PRICE_DOWN', market_id: mid, outcome_id: oid, old_odds: po.odds, new_odds: o.odds });
        if (po.type !== o.type) out.push({ type: (String(o.type).toUpperCase() === 'OPEN' ? 'RESUMED' : (String(o.type).toUpperCase() === 'SUSPENDED' ? 'SUSPENDED' : 'STATUS_CHANGE')), market_id: mid, outcome_id: oid, name: o.type });
      });
      p.odds.forEach(function (po, oid) { if (!m.odds.has(oid)) out.push({ type: 'REMOVED_OUTCOME', market_id: mid, outcome_id: oid, old_odds: po.odds }); });
    });
    prev.markets.forEach(function (p, mid) { if (!cur.markets.has(mid)) out.push({ type: 'REMOVED_MARKET', market_id: mid, name: p.name }); });
  }
  S.memory.set(fid, cur);
  while (S.memory.size > 60) S.memory.delete(S.memory.keys().next().value);
  return out.slice(0, 500);
}
function emptyMarks() { return { up: new Set(), down: new Set(), added: new Set(), removedOutcomes: new Set(), susp: new Set(), resumed: new Set(), isNew: false, removed: false, status: null }; }
function buildMarks(list) {
  var marks = new Map();
  list.forEach(function (c) {
    var mid = c.market_id === undefined || c.market_id === null ? '' : String(c.market_id);
    var oid = c.outcome_id === undefined || c.outcome_id === null ? '*' : String(c.outcome_id);
    var m = marks.get(mid) || emptyMarks();
    marks.set(mid, m);
    var t = String(c.type || '').toUpperCase();
    if (/NEW_MARKET|MARKET_ADDED|MARKET_NEW/.test(t)) m.isNew = true;
    else if (/REMOVED_MARKET|MARKET_REMOVED|MARKET_GONE/.test(t)) m.removed = true;
    else if (/NEW_OUTCOME|OUTCOME_ADDED/.test(t)) m.added.add(oid);
    else if (/REMOVED_OUTCOME|OUTCOME_REMOVED|OUTCOME_GONE/.test(t)) m.removedOutcomes.add(oid);
    else if (/SUSPEND|CLOSED/.test(t)) m.susp.add(oid);
    else if (/RESUME|REOPEN/.test(t) || (/STATUS_CHANG/.test(t) && String(c.new_status || '').toUpperCase() === 'OPEN')) m.resumed.add(oid);
    else if (/STATUS_CHANG/.test(t)) {
      var ns = String(c.new_status || '').toUpperCase();
      m.status = t + (ns ? ': ' + ns : '');
      if (ns === 'SUSPENDED') m.susp.add(oid);
    }
    else if (/PRICE_UP|ODDS_UP|_UP$/.test(t)) m.up.add(oid);
    else if (/PRICE_DOWN|ODDS_DOWN|_DOWN$/.test(t)) m.down.add(oid);
    else { m.status = t; }
  });
  return marks;
}
function marksSig(m) {
  if (!m) return '';
  return [m.isNew ? 1 : 0, m.removed ? 1 : 0, Array.from(m.up).join(','), Array.from(m.down).join(','), Array.from(m.added).join(','), Array.from(m.removedOutcomes).join(','), Array.from(m.susp).join(','), Array.from(m.resumed).join(','), m.status || ''].join(';');
}
function bundleSigFor(fid) {
  var s = summaryFor(fid);
  if (!s) return 'bez-sumaru';
  return [s.detail_at, s.overview_at, s.ws_at, s.market_count, s.outcome_count, s.stale ? 1 : 0, s.source, s.reference_at, s.complete_detail ? 1 : 0].join('|');
}
async function loadBundle(fid) {
  if (S.bundleLoading) { S.bundlePending = String(fid); return; }
  S.bundleLoading = true;
  try {
    var data = await api('/api/matches/' + encodeURIComponent(fid));
    var b = prepareBundle(data);
    var server = serverChanges(b);
    var derived = clientDiff(b);
    var list = server.length ? server : derived;
    S.changes = list;
    S.changesSource = server.length ? 'server (changes z API)' : 'klient (porovnanie behov v tejto relácii)';
    S.marks = buildMarks(list.concat(server.length ? derived : []));
    S.bundle = b;
    S.bundleAt = Date.now() / 1000;
    S.bundleSig = bundleSigFor(fid);
    S.detailError = null;
    if (!S.raw.forFid || S.raw.forFid !== String(fid) || S.raw.kindKey.indexOf(String(fid)) < 0) {
      S.raw = { kind: S.raw.kind === 'reference_raw' ? 'reference_raw' : 'raw', lines: [], hits: [], hitSet: new Set(), hit: -1, curLine: -1, forFid: String(fid), kindKey: '' };
    }
    renderDetail();
    rawSetSource(S.raw.kind, true);
    await loadMarketsPage({ silent: true });
  } catch (e) {
    S.detailError = 'Detail sa nepodarilo načítať: ' + e.message;
    if (!S.bundle || String(S.bundle.id) !== String(fid)) {
      S.bundle = null;
      S.markets.items = [];
      S.markets.total = 0;
      S.markets.error = e.message;
      S.marks = new Map();
      rawSetSource(S.raw.kind, true);
      renderMarkets();
      updatePager();
    }
    renderDetail();
    toast('Detail ' + fid + ': ' + e.message, 'bad');
  } finally {
    S.bundleLoading = false;
    if (S.bundlePending && S.bundlePending !== S.selected) { var next = S.bundlePending; S.bundlePending = null; loadBundle(next); }
    else S.bundlePending = null;
  }
}
function renderDetail() {
  var fid = S.selected;
  var card = $('#detail-card'), ph = $('#detail-placeholder');
  if (!fid) { card.hidden = true; ph.hidden = false; return; }
  card.hidden = false; ph.hidden = true;
  var sum = summaryFor(fid);
  var b = (S.bundle && String(S.bundle.id) === String(fid)) ? S.bundle : null;
  var fx = (b && b.fixture) || (sum && sum.fixture) || {};
  var title = b ? matchTitle(b) : (sum ? matchTitle(sum) : 'Zápas ' + fid);
  $('#detail-title').textContent = title;
  var link = safeUrl((b && b.link) || (sum && sum.link) || fx.link);
  $('#detail-open-fortuna').href = link || 'https://www.ifortuna.sk';
  var mode = matchMode(b || sum || {});
  var sub = ['ID: ' + fid];
  sub.push([(b && b.sport_name) || (sum && sum.sport_name), (b && b.league) || (sum && sum.league) || fx.tournament_name, (b && b.category_name) || (sum && sum.category_name)].filter(Boolean).join(' · ') || 'neznámy šport / liga');
  if (num(fx.start_ms)) sub.push('štart ' + fmtTs(num(fx.start_ms) / 1000));
  if (fx.status) sub.push('stav ' + fx.status);
  sub.push(mode || 'režim ?');
  if (b) sub.push('bundle načítaný ' + ago(S.bundleAt));
  else sub.push('bundle sa načítava…');
  $('#detail-sub').textContent = sub.join(' · ');
  renderDetailStats(b, sum);
  renderDetailIssues(b, sum);
  renderDetailChanges();
  $('#reference-fixture').textContent = fid;
}
function renderDetailStats(b, sum) {
  var box = $('#detail-stats');
  if (!box) return;
  var marketsCount = b ? (b.markets || []).length : num(sum && sum.market_count);
  var outcomesCount = b ? (b.markets || []).reduce(function (a, m) { return a + ((m.outcomes || []).length); }, 0) : num(sum && sum.outcome_count);
  var normTotal = b && b.__norm ? b.__norm.size : null;
  var normOk = 0;
  if (b && b.__norm) b.__norm.forEach(function (v) { if (v && v.normalized === true) normOk++; });
  var cells = [];
  function cell(k, v, small) { cells.push('<div><div class="k">' + esc(k) + '</div><div class="v' + (small ? ' small' : '') + '">' + v + '</div></div>'); }
  cell('Trhy', esc(marketsCount === null || marketsCount === undefined ? '–' : marketsCount));
  cell('Výsledky', esc(outcomesCount === null || outcomesCount === undefined ? '–' : outcomesCount));
  var issues = (b && b.issues) || (sum && sum.issues) || null;
  var ct = (issues && typeof issues.capture_times === 'object') ? issues.capture_times : null;
  var channels = (issues && typeof issues.channels === 'object') ? issues.channels : {};
  function chanCell(at, present) {
    if (at) return '<span data-ts="' + esc(String(at)) + '">' + esc(ago(at)) + '</span>';
    if (present === true) return '<span class="pill warn">dáta sú, čas neznámy</span>';
    return '<span class="meta">chýba</span>';
  }
  var detailAt = b ? num(b.detail_at) : num(sum && sum.detail_at);
  var detailPresent = channels.detail === true || (b ? b.complete_detail === true : sum && sum.complete_detail === true);
  cell('Čas zachytenia detailu', chanCell(detailAt, detailPresent), true);
  var overviewAt = b ? num(b.overview_at) : num(sum && sum.overview_at);
  var overviewPresent = channels.overview === true;
  cell('Čas zachytenia prehľadu', chanCell(overviewAt, overviewPresent), true);
  var wsAt = b ? num(b.ws_at) : num(sum && sum.ws_at);
  var wsPresent = ct && typeof ct.ws === 'boolean' ? ct.ws : null;
  cell('Čas WS dát', chanCell(wsAt, wsPresent), true);
  var source = (b && b.source) || (sum && sum.source) || '–';
  cell('Zdroj', '<span class="pill mut">' + esc(source) + '</span>', true);
  var complete = b ? b.complete_detail : (sum && sum.complete_detail);
  cell('Kompletnosť', complete ? '<span class="pill ok">kompletný detail</span>' : '<span class="pill warn">neúplný (len prehľad / čiastočne)</span>', true);
  var stale = b ? b.stale : (sum && sum.stale);
  cell('Stale', stale ? '<span class="pill warn">áno</span>' : '<span class="pill ok">nie</span>', true);
  var refKnown = hasReference(b) || hasReference(sum);
  var refAt = (b ? num(b.reference_at) : null) !== null ? num(b.reference_at) : num(sum && sum.reference_at);
  var refSrc = (b && b.reference_source) || (sum && sum.reference_source) || null;
  cell('Referencia', refKnown ? ('<span class="pill info">' + esc(refSrc || 'zdroj ?') + '</span> <span class="meta">' + (refAt ? esc(agoText(refAt)) : 'dáta sú, čas zachytenia neznámy') + '</span>') : '<span class="meta">žiadna</span>', true);
  cell('Normalizácia', normTotal ? (esc(normOk + ' / ' + normTotal) + ' <span class="meta">normalizovaných</span>') : '<span class="meta">server neposkytol</span>', true);
  cell('Zmeny (session)', esc(S.changes.length) + ' <span class="meta">' + esc(S.changesSource || '') + '</span>', true);
  var buckets = issues ? issueBuckets(issues) : null;
  cell('Chyby parsera (issues)', buckets ? (buckets.errors.length ? esc(String(buckets.errors.length)) : '<span class="pill ok">0</span>') : '<span class="meta">–</span>', true);
  cell('Diagnostika (nie chyby)', buckets ? esc(String(buckets.neutral.length)) + ' <span class="meta">počtov/dôkazov</span>' : '<span class="meta">–</span>', true);
  box.innerHTML = cells.join('');
}
function renderDetailIssues(b, sum) {
  var box = $('#detail-issues');
  if (!box) return;
  var issues = (b && b.issues) || (sum && sum.issues) || null;
  var diag = b ? b.normalization_diagnostics : null;
  var buckets = issues ? issueBuckets(issues) : { errors: [], neutral: [] };
  function chipList(list, cap) {
    if (!list.length) return '';
    var html = list.slice(0, cap).map(function (e) {
      return '<span class="chip">' + esc(e.path) + ': ' + esc(e.value) + '</span>';
    }).join('');
    if (list.length > cap) html += '<span class="chip">…ďalších ' + (list.length - cap) + '</span>';
    return html;
  }
  var bundleMeta = '';
  if (b) {
    var metaRows = '';
    [['id', b.id], ['source', b.source], ['online', b.online], ['run_id', b.run_id],
     ['captured_at', num(b.captured_at) ? agoText(b.captured_at) : b.captured_at],
     ['sport_name', b.sport_name], ['league', b.league], ['category_name', b.category_name],
     ['link', b.link]].forEach(function (pair) {
      if (pair[1] === undefined || pair[1] === null) return;
      metaRows += kv(pair[0], pair[1]);
    });
    if (metaRows) bundleMeta = '<details><summary class="meta">Metadáta bundle (provenancia záznamu)</summary><div class="kv">' + metaRows + '</div></details>';
  }
  box.innerHTML =
    (S.detailError ? '<div class="chips"><span class="pill bad">' + esc(S.detailError) + '</span></div>' : '') +
    '<h4>Chyby parsera a behu (' + buckets.errors.length + ')</h4>' +
    (buckets.errors.length ? '<div class="chips">' + chipList(buckets.errors, 24) + '</div>' : '<p class="meta">Žiadne invalid_*/error polia – nič sa nestratilo ticho.</p>') +
    '<h4>Diagnostické počty a dôkazy (nie chyby, ' + buckets.neutral.length + ')</h4>' +
    (buckets.neutral.length ? '<div class="chips">' + chipList(buckets.neutral, 24) + '</div><details><summary class="meta">celé issues (raw)</summary>' + renderValue(issues) + '</details>' : '<p class="meta">Bez diagnostických metadát.</p>') +
    (diag ? '<h4>Diagnostika normalizácie</h4>' + renderValue(diag) : '') +
    bundleMeta;
}
function changeLabel(c) {
  var t = String(c.type || 'ZMENA');
  var icon = /PRICE_UP|_UP$/.test(t) ? '▲ ' : (/PRICE_DOWN|_DOWN$/.test(t) ? '▼ ' : (/REMOVED|GONE/.test(t) ? '✕ ' : (/NEW|ADDED/.test(t) ? '＋ ' : (/SUSPEND|CLOSED/.test(t) ? '⏸ ' : (/RESUME|REOPEN/.test(t) ? '▶ ' : '• ')))));
  var parts = [icon + t];
  if (c.name) parts.push(String(c.name));
  if (c.market_id !== undefined && c.market_id !== null) parts.push('trh ' + c.market_id);
  if (c.outcome_id !== undefined && c.outcome_id !== null) parts.push('výsledok ' + c.outcome_id);
  if (c.old_odds !== undefined && c.old_odds !== null) parts.push(fmtOdds(c.old_odds) + ' → ' + fmtOdds(c.new_odds));
  else if (c.new_odds !== undefined && c.new_odds !== null) parts.push('kurz ' + fmtOdds(c.new_odds));
  if (c.old_status || c.new_status) parts.push('stav ' + (c.old_status || '?') + ' → ' + (c.new_status || '?'));
  if (c.reason) parts.push(String(c.reason));
  if (c.at) parts.push(ago(c.at));
  return parts.join(' · ');
}
function renderDetailChanges() {
  var box = $('#detail-changes');
  if (!box) return;
  var list = S.changes || [];
  var counts = new Map();
  list.forEach(function (c) { var t = String(c.type || '?'); counts.set(t, (counts.get(t) || 0) + 1); });
  if (!list.length) {
    box.innerHTML = '<h4>Zmeny</h4><p class="meta">Žiadne zmeny kurcov/stavov oproti predchádzajúcemu stavu v tejto relácii.</p>';
    return;
  }
  var chips = list.slice(0, MAX_CHANGES).map(function (c) { return '<span class="chip">' + esc(changeLabel(c)) + '</span>'; });
  if (list.length > MAX_CHANGES) chips.push('<span class="chip">…ďalších ' + (list.length - MAX_CHANGES) + ' (zvyšok nižšie v raw)</span>');
  var summary = Array.from(counts.entries()).map(function (e) { return e[0] + ': ' + e[1]; }).join(' · ');
  var table = '<details><summary class="meta">Všetky zmeny (' + list.length + ') – zdroj: ' + esc(S.changesSource) + '</summary><div class="tw"><table><thead><tr><th>Typ</th><th>Trh</th><th>Výsledok</th><th class="num">Predtým</th><th class="num">Teraz</th><th>Polia</th></tr></thead><tbody>' +
    list.slice(0, 300).map(function (c) {
      return '<tr><td>' + esc(c.type || '?') + '</td><td class="mono">' + esc(c.market_id === undefined || c.market_id === null ? '–' : c.market_id) + '</td><td class="mono">' + esc(c.outcome_id === undefined || c.outcome_id === null ? '–' : c.outcome_id) + '</td><td class="num">' + esc(c.old_odds === undefined || c.old_odds === null ? '–' : fmtOdds(c.old_odds)) + '</td><td class="num">' + esc(c.new_odds === undefined || c.new_odds === null ? '–' : fmtOdds(c.new_odds)) + '</td><td>' + renderValue(c.raw !== undefined ? c.raw : c) + '</td></tr>';
    }).join('') + '</tbody></table></div>' + (list.length > 300 ? '<p class="meta">Zobrazených prvých 300 zmien.</p>' : '') + '</details>';
  box.innerHTML = '<h4>Zmeny: ' + esc(summary) + '</h4><div class="chips">' + chips.join('') + '</div>' + table;
}
/* ------------------------------------------------------- 13. trhy: serverové stránkovanie */
function marketStatusOf(outcomes) {
  var list = outcomes || [];
  if (!list.length) return 'BEZ VÝSLEDKOV';
  var open = 0, susp = 0, other = 0;
  list.forEach(function (o) {
    var t = String(o.display_type || '').toUpperCase();
    if (t === 'OPEN') open++;
    else if (t === 'SUSPENDED') susp++;
    else other++;
  });
  if (open && !susp && !other) return 'OPEN';
  if (susp && !open && !other) return 'SUSPENDED';
  if (other && !open && !susp) return 'INÝ STAV';
  return 'ZMIEŠANÝ';
}
function marketStatusClass(st) {
  return st === 'OPEN' ? 'ok' : (st === 'SUSPENDED' ? 'warn' : (st === 'ZMIEŠANÝ' ? 'info' : 'mut'));
}
function updateStatusOptions() {
  var sel = $('#market-status');
  if (!sel) return;
  var types = new Set();
  ((S.bundle && S.bundle.markets) || []).forEach(function (m) { (m.outcomes || []).forEach(function (o) { if (o && o.display_type) types.add(String(o.display_type)); }); });
  (S.markets.items || []).forEach(function (m) { (m.outcomes || []).forEach(function (o) { if (o && o.display_type) types.add(String(o.display_type)); }); });
  var arr = Array.from(types).sort();
  var sig = arr.join(',');
  if (sel.__sig !== sig) {
    sel.innerHTML = '<option value="">všetky</option>' + arr.map(function (t) { return '<option value="' + esc(t) + '">' + esc(t) + '</option>'; }).join('');
    sel.__sig = sig;
  }
  sel.value = arr.indexOf(S.markets.status) >= 0 ? S.markets.status : '';
  if (!sel.value && S.markets.status) S.markets.status = '';
}
function setMarketsNotice(text, kind) {
  var el = $('#market-empty');
  if (!el) return;
  if (!text) { el.hidden = true; el.textContent = ''; el.className = 'empty'; return; }
  el.hidden = false;
  el.textContent = text;
  el.className = 'empty' + (kind === 'bad' ? ' bad' : '');
}
function updatePager() {
  var p = S.markets;
  var page = Math.floor(p.offset / p.limit) + 1;
  var pages = Math.max(1, Math.ceil((p.total || 0) / p.limit));
  if (page > pages) page = pages;
  var shown = p.items.length;
  var info = p.total
    ? ('Zobrazené ' + (p.offset + 1) + '–' + (p.offset + shown) + ' z ' + p.total + ' · strana ' + page + ' / ' + pages + (p.loading ? ' · načítavam…' : ''))
    : (p.loading ? 'načítavam…' : 'žiadne trhy na tejto strane');
  ['#market-page-info', '#market-page-info2'].forEach(function (s) { var el = $(s); if (el) el.textContent = info; });
  var total = $('#market-total');
  if (total) total.textContent = p.total ? ('spolu ' + p.total + ' trhov' + ((p.q || p.status || p.normalized) ? ' (filtrované)' : '') + ' · strana po ' + p.limit) : '–';
  var atStart = p.offset <= 0;
  var atEnd = p.total ? (p.offset + shown >= p.total) : true;
  ['#market-first', '#market-prev', '#market-prev2'].forEach(function (s) { var b = $(s); if (b) b.disabled = atStart || p.loading; });
  ['#market-next', '#market-next2', '#market-last'].forEach(function (s) { var b = $(s); if (b) b.disabled = atEnd || p.loading; });
  var jump = $('#market-page-jump');
  if (jump && document.activeElement !== jump) jump.value = String(page);
}
async function loadMarketsPage(opts) {
  opts = opts || {};
  if (!S.selected) return;
  var p = S.markets;
  var sig = [S.selected, p.offset, p.limit, p.q, p.status, p.normalized].join('|');
  p.requestSig = sig;
  p.loading = true;
  p.error = null;
  updatePager();
  var qs = new URLSearchParams();
  qs.set('offset', String(p.offset));
  qs.set('limit', String(p.limit));
  if (p.q) qs.set('q', p.q);
  if (p.status) qs.set('status', p.status);
  if (p.normalized) qs.set('normalized', p.normalized);
  var retry = false;
  try {
    var r = await api('/api/matches/' + encodeURIComponent(S.selected) + '/markets?' + qs.toString());
    if (p.requestSig !== sig) return;
    p.items = Array.isArray(r.items) ? r.items : [];
    var total = num(r.total);
    p.total = total === null ? p.items.length : total;
    var off = num(r.offset); if (off !== null) p.offset = off;
    var lim = num(r.limit); if (lim !== null) p.limit = lim;
    renderMarkets();
  } catch (e) {
    if (p.requestSig !== sig) return;
    if (e.status === 400 && p.limit > 80) { retry = true; p.limit = 80; toast('Server odmietol limit stránky – skúšam 80.', 'bad'); }
    else {
      p.error = e.message;
      setMarketsNotice('Trhy sa nepodarilo načítať: ' + e.message + ' (skús Obnoviť detail)', 'bad');
      toast('Trhy: ' + e.message, 'bad');
    }
  } finally {
    p.loading = false;
    updatePager();
  }
  if (retry) loadMarketsPage(opts);
}
function groupValue(m, by) {
  if (by === 'type') return String(m.market_type_name || m.market_type_id || 'neznámy typ');
  if (by === 'status') return marketStatusOf(m.outcomes);
  if (by === 'source') return String(m.source || '?') + ' / ' + String(m.endpoint || '?');
  return 'všetko';
}
function buildGroupHead(item) {
  var el = document.createElement('div');
  el.className = 'group-head';
  el.textContent = item.label + ' (' + item.count + ' na tejto strane)';
  return el;
}
function outcomeMark(x, marks) {
  var oid = String(x.id);
  var cls = '', arrow = '';
  if (marks) {
    if (marks.up && marks.up.has(oid)) { cls = 'up'; arrow = '▲'; }
    else if (marks.down && marks.down.has(oid)) { cls = 'down'; arrow = '▼'; }
    else if (marks.added && marks.added.has(oid)) { cls = 'up'; arrow = 'nový'; }
    else if (marks.susp && marks.susp.has(oid)) { cls = ''; arrow = '⏸'; }
  }
  var prev = num(x.previous_odds);
  if (!arrow && prev !== null && num(x.odds) !== null && prev !== num(x.odds)) {
    cls = num(x.odds) > prev ? 'up' : 'down';
    arrow = num(x.odds) > prev ? '↑' : '↓';
  }
  return { cls: cls, arrow: arrow, prev: prev };
}
function outcomesTable(m, marks) {
  var list = m.outcomes || [];
  if (!list.length) return '<p class="meta">Trh nemá výsledky v tejto odpovedi.</p>';
  var rows = list.map(function (x) {
    var mk = outcomeMark(x, marks);
    var st = x.display_type === undefined || x.display_type === null ? '–' : String(x.display_type);
    var stCls = st === 'OPEN' ? 'st-OPEN' : (st === 'SUSPENDED' ? 'st-SUSPENDED' : '');
    var removed = marks && marks.removedOutcomes && marks.removedOutcomes.has(String(x.id));
    var badges = (x.badges && x.badges.length) ? x.badges.map(function (b) { return '<span class="chip">' + esc(typeof b === 'object' ? JSON.stringify(b) : b) + '</span>'; }).join(' ') : '–';
    return '<tr>' +
      '<td>' + esc(x.name || '–') + (x.raw_name && x.raw_name !== x.name ? '<div class="meta">raw: ' + esc(x.raw_name) + '</div>' : '') + (x.long_name ? '<div class="meta">' + esc(x.long_name) + '</div>' : '') + '</td>' +
      '<td class="num"><span class="odds ' + mk.cls + '">' + esc(fmtOdds(x.odds)) + ' ' + esc(mk.arrow) + '</span>' + (mk.prev !== null ? '<div class="meta">predtým ' + esc(fmtOdds(mk.prev)) + '</div>' : '') + '</td>' +
      '<td class="' + stCls + '">' + esc(st) + (removed ? ' <span class="ind gone">odstránený</span>' : '') + '</td>' +
      '<td class="mono">' + esc(x.id) + '</td>' +
      '<td class="mono">' + esc(x.option_type_id === undefined || x.option_type_id === null ? '–' : x.option_type_id) + '</td>' +
      '<td class="num mono">' + esc(x.row_order === undefined || x.row_order === null ? '–' : x.row_order) + ' / ' + esc(x.column_order === undefined || x.column_order === null ? '–' : x.column_order) + '</td>' +
      '<td class="mono">' + (x.specifiers === undefined || x.specifiers === null ? '–' : esc(typeof x.specifiers === 'string' ? x.specifiers : JSON.stringify(x.specifiers))) + '</td>' +
      '<td>' + badges + '</td>' +
      '<td><details><summary class="meta">všetky polia výsledku</summary>' + renderValue(x) + '</details></td>' +
      '</tr>';
  }).join('');
  return '<div class="tw"><table><thead><tr><th>Výsledok</th><th class="num">Kurz</th><th>Stav</th><th>ID</th><th>option_type_id</th><th class="num">poradie r/c</th><th>špecifikátory</th><th>odznaky</th><th>polia</th></tr></thead><tbody>' + rows + '</tbody></table></div>';
}
function normBlock(m) {
  var norm = (m.normalization && typeof m.normalization === 'object' && Object.keys(m.normalization).length) ? m.normalization : normInfo(m.id);
  var diag = S.bundle ? S.bundle.normalization_diagnostics : null;
  if (!norm) {
    return '<p class="meta">Server pre tento trh neposlal diagnostiku normalizácie (pole <code>normalization</code>).</p>' + (diag ? '<details><summary class="meta">diagnostika normalizácie (bundle)</summary>' + renderValue(diag) + '</details>' : '');
  }
  var badge = norm.normalized === true ? '<span class="pill ok">normalizovaný</span>' : (norm.normalized === false ? '<span class="pill warn">nenormalizovaný</span>' : '<span class="pill mut">neznáme</span>');
  var rows = '';
  ['keys', 'key', 'reason', 'rule', 'evidence', 'normalized'].forEach(function (k) {
    if (norm[k] === undefined || norm[k] === null) return;
    if (k === 'normalized') return;
    rows += kv(k, norm[k]);
  });
  Object.keys(norm).forEach(function (k) {
    if (['keys', 'key', 'reason', 'rule', 'evidence', 'normalized'].indexOf(k) >= 0) return;
    rows += kv(k, norm[k]);
  });
  return '<div class="row">' + badge + '</div>' + (rows ? '<div class="kv" style="margin-top:6px">' + rows + '</div>' : '');
}
function rawMarket(b, mid) {
  if (!b) return null;
  if (!b.__rawById) {
    b.__rawById = new Map();
    (b.raw || []).forEach(function (x) { if (x && x.id !== undefined && x.id !== null) b.__rawById.set(String(x.id), x); });
  }
  return b.__rawById.get(String(mid)) || null;
}
function rawEvidence(m) {
  var raw = rawMarket(S.bundle, m.id);
  if (!raw) {
    return '<p class="meta">Trh sa v raw odpovedi scrapera nenachádza (zdroj ' + esc(m.source || '?') + ' / ' + esc(m.endpoint || '?' ) + '). Raw dôkaz pre tento trh nie je k dispozícii.</p>';
  }
  return '<div class="row"><button type="button" class="btn" data-act="raw-jump" data-mid="' + esc(m.id) + '">Skok v raw prehliadači</button></div>' + renderValue(raw);
}
function marketSig(m, idx) {
  var odds = (m.outcomes || []).map(function (x) { return String(x.id) + ':' + (x.odds === undefined || x.odds === null ? '' : x.odds) + ':' + (x.display_type || ''); }).join(',');
  var marks = S.marks.get(String(m.id));
  return [idx, m.id, m.name, m.raw_name, m.market_type_name, m.market_type_id, m.kind, m.variant, m.source, m.endpoint, m.received_at, m.order, m.overview ? 1 : 0, JSON.stringify(m.specifiers === undefined ? null : m.specifiers), S.expanded.has(String(m.id)) ? 1 : 0, marks ? marksSig(marks) : '', odds].join('|');
}
function buildMarket(m, idx) {
  var mid = String(m.id);
  var marks = S.marks.get(mid) || null;
  var st = marketStatusOf(m.outcomes);
  var expanded = S.expanded.has(mid);
  var node = document.createElement('div');
  node.className = 'market' + (marks && (marks.isNew || (marks.added && marks.added.size)) ? ' new' : '');
  node.setAttribute('data-mid', mid);
  var preview = (m.outcomes || []).slice(0, 4).map(function (x) {
    var mk = outcomeMark(x, marks);
    return '<span class="odds ' + mk.cls + '">' + esc(x.name || '?') + ' ' + esc(fmtOdds(x.odds)) + (mk.arrow ? ' ' + esc(mk.arrow) : '') + '</span>';
  }).join(' · ');
  var flags = [];
  if (marks && marks.isNew) flags.push('<span class="ind new">nový</span>');
  if (marks && marks.up && marks.up.size) flags.push('<span class="ind up">▲</span>');
  if (marks && marks.down && marks.down.size) flags.push('<span class="ind down">▼</span>');
  if (marks && marks.susp && marks.susp.size) flags.push('<span class="ind susp">pozastavený</span>');
  if (marks && marks.added && marks.added.size) flags.push('<span class="ind new">+výsledok</span>');
  if (marks && marks.removedOutcomes && marks.removedOutcomes.size) flags.push('<span class="ind gone">−výsledok</span>');
  if (marks && marks.status) flags.push('<span class="ind susp">' + esc(marks.status) + '</span>');
  var recv = num(m.received_at);
  var ageCls = recv && (Date.now() / 1000 - recv) > MARKET_STALE_SEC ? '<span class="ind stale">starý</span>' : '';
  var norm = (m.normalization && typeof m.normalization === 'object' && Object.keys(m.normalization).length) ? m.normalization : normInfo(m.id);
  var normHtml = norm ? (norm.normalized === true ? '<span class="pill ok">norm</span>' : (norm.normalized === false ? '<span class="pill warn">nennorm</span>' : '<span class="pill mut">norm ?</span>')) : '<span class="meta">–</span>';
  node.innerHTML =
    '<div class="market-head">' +
      '<button type="button" class="exp" data-act="toggle" data-mid="' + esc(mid) + '" aria-expanded="' + (expanded ? 'true' : 'false') + '" aria-controls="mk-' + esc(mid) + '" data-fkey="exp:' + esc(mid) + '">' + (expanded ? '▾' : '▸') + '</button>' +
      '<div class="m-name">#' + esc(idx) + ' ' + esc(m.name || '–') + (m.raw_name && m.raw_name !== m.name ? '<div class="meta">raw: ' + esc(m.raw_name) + '</div>' : '') + '</div>' +
      '<div class="m-type">' + esc(m.market_type_name || m.market_type_id || 'neznámy typ') + (m.variant ? ' <span class="meta">/ ' + esc(m.variant) + '</span>' : '') + (m.synthetic_group_key ? ' <span class="chip" title="synthetic_group_key">syn</span>' : '') + '</div>' +
      '<div><span class="pill ' + marketStatusClass(st) + '">' + esc(st) + '</span> ' + flags.join(' ') + '</div>' +
      '<div class="meta">' + esc((m.outcomes || []).length) + ' výsledkov</div>' +
      '<div class="m-odds">' + (preview || '<span class="meta">bez kurzov</span>') + '</div>' +
      '<div class="meta">' + esc(m.source || '?') + ' / ' + esc(m.endpoint || '?') + '</div>' +
      '<div class="m-age meta">' + (recv ? '<span data-ts="' + esc(String(recv)) + '">' + esc(ago(recv)) + '</span>' : '–') + ' ' + ageCls + '</div>' +
      '<div>' + normHtml + '</div>' +
    '</div>' +
    (expanded ? '<div class="market-body" id="mk-' + esc(mid) + '">' + marketBody(m, marks) + '</div>' : '');
  return node;
}
function marketBody(m, marks) {
  var parts = [];
  parts.push('<h5>Polia trhu (všetko, čo prišlo z API)</h5><div class="kv">' + Object.keys(m).map(function (k) {
    if (k === 'outcomes') return kv('outcomes', 'výsledky: ' + ((m.outcomes || []).length) + ' (v tabuľke nižšie)');
    return kv(k, m[k]);
  }).join('') + '</div>');
  parts.push('<h5>Normalizácia</h5>' + normBlock(m));
  parts.push('<h5>Výsledky (' + ((m.outcomes || []).length) + ')</h5>' + outcomesTable(m, marks));
  parts.push('<h5>Raw dôkaz</h5>' + rawEvidence(m));
  return parts.join('');
}
function renderMarkets() {
  var p = S.markets;
  var list = $('#market-list');
  updateStatusOptions();
  var merged = (p.items || []).map(function (it) {
    var full = (S.bundle && S.bundle.__byId && it && it.id !== undefined) ? S.bundle.__byId.get(String(it.id)) : null;
    var m = Object.assign({}, full || {}, it || {});
    if (m.name === undefined || m.name === null) m.name = pick(it, ['rawName', 'market_name', 'marketTypeName']);
    if (m.market_type_id === undefined) m.market_type_id = pick(it, ['marketTypeId', 'market_type']);
    if (m.market_type_name === undefined) m.market_type_name = pick(it, ['marketTypeName']);
    if (num(m.received_at) === null) m.received_at = num(pick(it, ['receivedAt'])) || (full ? full.received_at : null);
    if (!Array.isArray(m.outcomes)) m.outcomes = (full && Array.isArray(full.outcomes)) ? full.outcomes : [];
    return m;
  });
  var items = [];
  if (p.group === 'none') {
    merged.forEach(function (m, i) { items.push({ kind: 'market', m: m, idx: p.offset + i + 1 }); });
  } else {
    var groups = new Map();
    merged.forEach(function (m, i) {
      var g = groupValue(m, p.group);
      if (!groups.has(g)) groups.set(g, []);
      groups.get(g).push({ kind: 'market', m: m, idx: p.offset + i + 1 });
    });
    Array.from(groups.keys()).sort().forEach(function (g) {
      var groupItems = groups.get(g);
      items.push({ kind: 'group', key: 'g:' + p.group + ':' + g, label: p.group === 'status' ? 'stav: ' + g : g, count: groupItems.length });
      groupItems.forEach(function (x) { items.push(x); });
    });
  }
  keyed(list, items, {
    key: function (item) { return item.kind === 'group' ? item.key : 'm:' + item.m.id; },
    sig: function (item) { return item.kind === 'group' ? ('group|' + item.label + '|' + item.count) : ('m|' + marketSig(item.m, item.idx)); },
    build: function (item) { return item.kind === 'group' ? buildGroupHead(item) : buildMarket(item.m, item.idx); }
  });
  if (p.error) setMarketsNotice('Chyba: ' + p.error, 'bad');
  else if (!merged.length) setMarketsNotice(p.total > 0 ? ('Na tejto strane nie sú žiadne trhy (total ' + p.total + ') – skús inú stranu alebo zruš filtre.') : 'Žiadny trh nezodpovedá filtrom na tejto vzorke.', p.total > 0 ? 'bad' : '');
  else setMarketsNotice('');
  if (p.group !== 'none' && merged.length) {
    var note = $('#market-group-note');
    if (!note) {
      note = document.createElement('p');
      note.id = 'market-group-note';
      note.className = 'meta';
      $('#market-pager').parentNode.insertBefore(note, $('#market-list'));
    }
    note.textContent = 'Zoskupenie podľa ' + (p.group === 'type' ? 'typu trhu' : (p.group === 'status' ? 'stavu' : 'zdroja')) + ' platí pre zobrazenú stranu (' + merged.length + ' trhov z ' + p.total + ').';
  } else {
    var old = $('#market-group-note');
    if (old) old.remove();
  }
}

/* ------------------------------------------------------- 14. raw prehliadač (virtualizovaný) */
function rawSetSource(kind, keepSearch) {
  var b = S.bundle;
  S.raw.kind = kind === 'reference_raw' ? 'reference_raw' : 'raw';
  var lines = [];
  if (b && String(b.id) === String(S.selected)) {
    if (!b.__rawCache) b.__rawCache = {};
    if (!b.__rawCache[S.raw.kind]) {
      var obj = S.raw.kind === 'reference_raw' ? b.reference_raw : b.raw;
      if (obj === null || obj === undefined) b.__rawCache[S.raw.kind] = [];
      else {
        try { b.__rawCache[S.raw.kind] = JSON.stringify(obj, null, 2).split('\n'); }
        catch (e) { b.__rawCache[S.raw.kind] = []; }
      }
    }
    lines = b.__rawCache[S.raw.kind];
  }
  S.raw.lines = lines;
  S.raw.forFid = S.selected;
  S.raw.kindKey = S.raw.kind + ':' + (S.selected || '');
  if (!keepSearch) { var inp = $('#raw-search'); if (inp) inp.value = ''; }
  S.raw.hits = []; S.raw.hitSet = new Set(); S.raw.hit = -1; S.raw.curLine = -1;
  var has = lines.length > 0;
  var viewer = $('#raw-viewer'), empty = $('#raw-empty');
  if (viewer) { viewer.hidden = !has; viewer.scrollTop = 0; }
  if (empty) empty.hidden = has;
  var bytes = 0;
  for (var i = 0; i < lines.length; i++) bytes += lines[i].length + 1;
  $('#raw-count').textContent = has ? (lines.length + ' riadkov') : '–';
  var info = '';
  if (has) {
    if (S.raw.kind === 'reference_raw') info = 'referencia ' + ((b && b.reference_source) || '?') + ' · zachytená ' + (b && num(b.reference_at) ? ago(b.reference_at) : '–') + ' · ' + fmtBytes(bytes);
    else info = 'scraper raw (REST detail) · ' + fmtBytes(bytes);
  }
  var infoEl = $('#raw-info'); if (infoEl) infoEl.textContent = info || '–';
  paintRaw();
}
function paintRaw() {
  var box = $('#raw-viewer'), spacer = $('#raw-spacer');
  if (!box || !spacer) return;
  var lines = S.raw.lines;
  spacer.style.height = (lines.length * RAW_LINE_H) + 'px';
  if (!lines.length) { spacer.innerHTML = ''; return; }
  var vh = box.clientHeight || 320;
  var first = Math.max(0, Math.floor(box.scrollTop / RAW_LINE_H) - 3);
  var count = Math.ceil(vh / RAW_LINE_H) + 6;
  var last = Math.min(lines.length, first + count);
  var html = '';
  for (var i = first; i < last; i++) {
    var cls = 'vline';
    if (S.raw.hitSet.has(i)) cls += ' hit';
    if (S.raw.curLine === i) cls += ' cur';
    var text = String(i + 1);
    while (text.length < 6) text = ' ' + text;
    html += '<div class="' + cls + '" style="top:' + (i * RAW_LINE_H) + 'px">' + esc(text + '  ' + lines[i]) + '</div>';
  }
  spacer.innerHTML = html;
}
function rawSearch(pattern) {
  var p = String(pattern || '').toLowerCase();
  S.raw.hits = []; S.raw.hitSet = new Set(); S.raw.hit = -1; S.raw.curLine = -1;
  if (!p) { $('#raw-count').textContent = S.raw.lines.length ? (S.raw.lines.length + ' riadkov') : '–'; paintRaw(); return; }
  var capped = false;
  for (var i = 0; i < S.raw.lines.length; i++) {
    if (S.raw.lines[i].toLowerCase().indexOf(p) >= 0) {
      S.raw.hits.push(i); S.raw.hitSet.add(i);
      if (S.raw.hits.length >= 2000) { capped = true; break; }
    }
  }
  $('#raw-count').textContent = (S.raw.hits.length || 0) + ' zásahov' + (capped ? ' (orezané na 2000)' : '') + ' z ' + S.raw.lines.length + ' riadkov';
  if (S.raw.hits.length) gotoRawHit(0);
  else paintRaw();
}
function gotoRawHit(delta) {
  var hits = S.raw.hits;
  if (!hits.length) return;
  S.raw.hit = (S.raw.hit + delta + hits.length) % hits.length;
  S.raw.curLine = hits[S.raw.hit];
  var box = $('#raw-viewer');
  if (box) box.scrollTop = Math.max(0, S.raw.curLine * RAW_LINE_H - box.clientHeight / 2);
  paintRaw();
  $('#raw-count').textContent = (S.raw.hit + 1) + ' / ' + hits.length + ' zásahov';
}
function jumpRawToMarket(mid) {
  if (!S.bundle) { toast('Najprv načítaj detail zápasu.', 'bad'); return; }
  var needle = '"id": "' + String(mid) + '"';
  var inp = $('#raw-search');
  rawSetSource('raw', true);
  rawSearch(needle);
  if (!S.raw.hits.length) {
    rawSetSource('reference_raw', true);
    rawSearch(needle);
    if (S.raw.hits.length) { var sel = $('#raw-source'); if (sel) sel.value = 'reference_raw'; }
  } else { var sel2 = $('#raw-source'); if (sel2) sel2.value = 'raw'; }
  if (!S.raw.hits.length) { toast('Trh ' + mid + ' sa v raw ani reference nenašiel.', 'bad'); return; }
  if (inp) inp.value = needle;
  gotoRawHit(0);
}

/* ------------------------------------------------------- 15. obnova detailu pri zmene dát */
function refreshDetailFromSummary() {
  var fid = S.selected;
  if (!fid) return;
  renderDetail();
  if (!summaryFor(fid)) return;
  if (S.bundleLoading) return;
  if (!S.bundle || String(S.bundle.id) !== String(fid)) { loadBundle(fid); return; }
  var sig = bundleSigFor(fid);
  if (sig !== S.bundleSig && (Date.now() / 1000 - S.bundleAt) > 2) loadBundle(fid);
}
/* ------------------------------------------------------- 16. porovnanie scraper vs. referencia */
async function loadCompare() {
  var fid = S.selected;
  if (!fid) { toast('Najprv vyber zápas.', 'bad'); return; }
  if (S.compare.loading) return;
  S.compare.loading = true;
  var panel = $('#compare-panel');
  if (panel) panel.hidden = false;
  var st = $('#compare-status');
  if (st) { st.className = 'pill mut'; st.textContent = 'načítavam…'; }
  try {
    var data = await api('/api/compare/' + encodeURIComponent(fid));
    S.compare = { fid: String(fid), data: data, at: Date.now() / 1000, loading: false, error: null, page: 0, pageSize: S.compare.pageSize };
  } catch (e) {
    S.compare = { fid: String(fid), data: null, at: 0, loading: false, error: e.message, page: 0, pageSize: S.compare.pageSize };
    toast('Porovnanie: ' + e.message, 'bad');
  }
  renderCompare();
}
function oName(o) { return String(pick(o, ['name', 'raw_name']) || ''); }
function oOdds(o) { return num(pick(o, ['odds', 'price'])); }
function oId(o) { return String(pick(o, ['id', 'outcome_id', 'outcomeId']) || ''); }
function refMarketId(m) { return String(pick(m, ['id', 'market_id', 'marketId']) || ''); }
function refMarketName(m) { return String(pick(m, ['name', 'market_name', 'marketTypeName']) || ''); }
function refOutcomeList(m) { var o = pick(m, ['outcomes', 'outcome_list']); return Array.isArray(o) ? o : []; }
function compareRows() {
  var data = S.compare.data || {};
  var actual = (data.actual && Array.isArray(data.actual.markets)) ? data.actual.markets : [];
  var reference = (data.reference && Array.isArray(data.reference.markets)) ? data.reference.markets : [];
  var refById = new Map();
  reference.forEach(function (m) { var id = refMarketId(m); if (id) refById.set(id, m); });
  var issueByMarket = new Map(), issueByOutcome = new Map();
  (Array.isArray(data.issues) ? data.issues : []).forEach(function (i) {
    if (!i || typeof i !== 'object') return;
    if (i.market_id !== undefined && i.market_id !== null) issueByMarket.set(String(i.market_id), i);
    if (i.outcome_id !== undefined && i.outcome_id !== null) issueByOutcome.set(String(i.outcome_id), i);
  });
  var rows = [];
  actual.forEach(function (m) {
    var id = String(m.id);
    var r = refById.get(id) || null;
    if (r) refById.delete(id);
    rows.push({ mid: id, a: m, r: r });
  });
  refById.forEach(function (r, id) { rows.push({ mid: id, a: null, r: r }); });
  rows.forEach(function (row) { row.issue = issueByMarket.get(row.mid) || null; row.issueOutcome = issueByOutcome; });
  return rows;
}
function oddsCellHtml(outcomes, peerList, issueByOutcome) {
  if (!outcomes.length) return '<span class="meta">–</span>';
  var peer = new Map();
  peerList.forEach(function (o) { var id = oId(o); if (id) peer.set(id, o); });
  var html = outcomes.slice(0, 10).map(function (o) {
    var id = oId(o), odds = oOdds(o), cls = '';
    if (peer.has(id)) {
      var po = oOdds(peer.get(id));
      if (po !== null && odds !== null && po !== odds) cls = odds > po ? 'up' : 'down';
    } else if (id) cls = 'removed';
    var issue = id ? issueByOutcome.get(id) : null;
    var flag = issue ? ' <span class="ind ' + (String(issue.severity) === 'error' ? 'down' : 'susp') + '" title="' + esc(issue.type || '') + '">!</span>' : '';
    return '<span class="odds ' + cls + '">' + esc(oName(o) || id || '?') + ' ' + esc(fmtOdds(odds)) + '</span>' + flag;
  }).join(' · ');
  if (outcomes.length > 10) html += ' <span class="meta">…+' + (outcomes.length - 10) + '</span>';
  return html;
}
function renderCompareTable() {
  var box = $('#compare-table');
  if (!box) return;
  var rows = compareRows();
  var c = S.compare;
  var pages = Math.max(1, Math.ceil(rows.length / c.pageSize));
  if (c.page >= pages) c.page = pages - 1;
  if (c.page < 0) c.page = 0;
  var slice = rows.slice(c.page * c.pageSize, c.page * c.pageSize + c.pageSize);
  if (!rows.length) {
    box.innerHTML = '<p class="empty">Referencia ani scraper nevrátili žiadne trhy na porovnanie.</p>';
  } else {
    var body = slice.map(function (row) {
      var a = row.a, r = row.r;
      var aOut = (a && Array.isArray(a.outcomes)) ? a.outcomes : [];
      var rOut = r ? refOutcomeList(r) : [];
      var st = row.issue ? '<span class="pill ' + (String(row.issue.severity) === 'error' ? 'bad' : 'warn') + '">' + esc(row.issue.type || '?') + '</span>' : (a && r ? '<span class="pill ok">zhoda ID</span>' : '<span class="pill warn">chýba na jednej strane</span>');
      return '<tr>' +
        '<td class="mono">' + esc(row.mid) + '</td>' +
        '<td>' + (a ? esc(a.name || '–') + '<div class="meta">' + esc(a.market_type_name || a.market_type_id || '') + ' · ' + esc(marketStatusOf(aOut)) + '</div>' : '<span class="meta">chýba v scraperi</span>') + '</td>' +
        '<td>' + (r ? esc(refMarketName(r) || '–') + '<div class="meta">' + esc(pick(r, ['marketTypeName', 'marketTypeId']) || '') + ' · ' + esc(marketStatusOf(rOut.map(function (o) { return { display_type: pick(o, ['displayType', 'display_type', 'status']), odds: oOdds(o) }; }))) + '</div>' : '<span class="meta">chýba v referencii</span>') + '</td>' +
        '<td class="num">' + esc(aOut.length) + ' / ' + esc(rOut.length) + '</td>' +
        '<td>' + oddsCellHtml(aOut, rOut, row.issueOutcome) + '</td>' +
        '<td>' + oddsCellHtml(rOut, aOut, row.issueOutcome) + '</td>' +
        '<td>' + st + '</td>' +
        '</tr>';
    }).join('');
    box.innerHTML = '<table><thead><tr><th>ID trhu</th><th>Trh (scraper)</th><th>Trh (referencia)</th><th class="num">výsl. S/R</th><th>Kurzy S</th><th>Kurzy R</th><th>Stav</th></tr></thead><tbody>' + body + '</tbody></table>';
  }
  var info = 'Trhy: ' + rows.length + ' · strana ' + (c.page + 1) + ' / ' + pages + (rows.length > c.pageSize ? ' (zobrazujem ' + slice.length + ')' : '');
  var el = $('#compare-page-info');
  if (el) el.textContent = info;
  var prev = $('#compare-prev'), next = $('#compare-next');
  if (prev) prev.disabled = c.page <= 0;
  if (next) next.disabled = c.page >= pages - 1;
}
function renderCompare() {
  var panel = $('#compare-panel');
  if (!panel) return;
  var fid = S.selected;
  var c = S.compare;
  if (!fid || !c || String(c.fid) !== String(fid)) { panel.hidden = true; return; }
  panel.hidden = false;
  if (c.error) {
    $('#compare-status').className = 'pill bad';
    $('#compare-status').textContent = 'chyba porovnania';
    $('#compare-reference-badge').className = 'pill mut';
    $('#compare-reference-badge').textContent = '–';
    $('#compare-meta').textContent = c.error;
    $('#compare-issues').innerHTML = '<p class="empty">Porovnanie sa nepodarilo načítať: ' + esc(c.error) + '</p>';
    $('#compare-table').innerHTML = '';
    return;
  }
  if (!c.data) return;
  var data = c.data;
  var issues = Array.isArray(data.issues) ? data.issues : [];
  var ver = data.verification;
  var verText = (typeof ver === 'string') ? ver : (ver && typeof ver === 'object' ? pick(ver, ['verdict', 'status', 'result', 'source']) : null);
  var verIsVerdict = verText !== null && /^(PASS|FAIL|INCONCLUSIVE)$/.test(String(verText).toUpperCase());
  var verdict = verIsVerdict ? String(verText).toUpperCase() : null;
  if (!verdict) {
    if (issues.some(function (i) { return String(i && i.severity) === 'error' || String(i && i.status) === 'FAIL'; })) verdict = 'FAIL';
    else if (issues.length) verdict = 'INCONCLUSIVE';
  }
  var vs = $('#compare-status');
  vs.className = 'pill ' + (verdict === 'PASS' ? 'ok' : (verdict === 'FAIL' ? 'bad' : (verdict === 'INCONCLUSIVE' ? 'warn' : 'mut')));
  vs.textContent = verdict ? verdict : 'bez rozdielov hlásených serverom';
  vs.title = verIsVerdict ? 'verdikt z API' : (verdict === 'FAIL' ? 'odvodené: aspoň jedna položka má status FAIL / severity error' : (verdict === 'INCONCLUSIVE' ? 'odvodené: issues existujú, ale žiadne nie je FAIL (napr. chýbajúca referencia, stale alebo nejednoznačné metadata)' : 'API nevrátilo issues ani verdikt; PASS sa neodvodzuje automaticky'));
  var ref = data.reference || null;
  var badge = $('#compare-reference-badge');
  if (!ref) {
    badge.className = 'pill warn';
    badge.textContent = 'bez referencie (REFERENCE_UNAVAILABLE)';
  } else {
    var src = String(ref.source || '?');
    badge.className = 'pill ' + (src === 'MANUAL' ? 'warn' : (src === 'WEB_UI' || src === 'INDEPENDENT_REST' || src === 'BROWSER_REST' ? 'info' : 'ok'));
    badge.textContent = 'referencia: ' + src + (src === 'MANUAL' ? ' (neoverené)' : (src === 'BROWSER_REST' ? ' (zachytená odpoveď → parser, bez nového fetchu)' : ''));
  }
  var parts = ['stiahnuté ' + ago(c.at)];
  if (ref && num(ref.captured_at)) parts.push('referencia zachytená ' + ago(ref.captured_at) + ' (' + fmtTs(ref.captured_at) + ')');
  if (ref && Array.isArray(ref.errors) && ref.errors.length) parts.push('chyby importu: ' + ref.errors.length);
  parts.push('issues: ' + issues.length);
  var actualAt = num(data.actual && (data.actual.detail_at || data.actual.ws_at));
  if (actualAt) parts.push('scraper dáta ' + ago(actualAt));
  $('#compare-meta').textContent = parts.join(' · ');
  var box = $('#compare-issues');
  if (!issues.length) {
    box.innerHTML = '<p class="meta">Server nevrátil žiadne issues.' + (verdict ? ' Verdikt: ' + esc(verdict) + '.' : '') + '</p>';
  } else {
    var counts = new Map();
    issues.forEach(function (i) { var k = String((i && i.type) || '?') + ' · ' + String((i && i.severity) || '?'); counts.set(k, (counts.get(k) || 0) + 1); });
    var rows = issues.slice(0, 200).map(function (i) {
      var link = safeUrl(i && i.link);
      var sev = String(i.severity || '?');
      return '<div class="issue"><div class="hd">' +
        '<span class="pill ' + (sev === 'error' ? 'bad' : (sev === 'warning' ? 'warn' : 'mut')) + '">' + esc(sev) + '</span>' +
        '<span class="pill ' + (String(i.status) === 'FAIL' ? 'bad' : 'warn') + '">' + esc(i.status || '?') + '</span>' +
        '<b>' + esc(i.type || '?') + '</b>' +
        '<span class="meta">' + esc([i.match, i.sport, i.tournament].filter(Boolean).join(' · ')) + '</span>' +
        (i.market_id !== undefined && i.market_id !== null ? '<span class="chip">trh ' + esc(i.market_id) + '</span>' : '') +
        (i.outcome_id !== undefined && i.outcome_id !== null ? '<span class="chip">výsledok ' + esc(i.outcome_id) + '</span>' : '') +
        (link ? ' <a href="' + esc(link) + '" target="_blank" rel="noopener">Fortuna ↗</a>' : '') +
        '</div>' +
        '<details><summary class="meta">očakávané / skutočné / raw dôkaz</summary>' +
          '<div class="kv">' + kv('expected', i.expected !== undefined ? i.expected : null) + kv('actual', i.actual !== undefined ? i.actual : null) + kv('absolute_difference', i.absolute_difference !== undefined ? i.absolute_difference : null) + kv('actual_at', num(i.actual_at) ? agoText(i.actual_at) : null) + kv('reference_at', num(i.reference_at) ? agoText(i.reference_at) : null) + kv('reference_source', i.reference_source !== undefined ? i.reference_source : null) + '</div>' +
          '<h5>raw</h5>' + renderValue(i.raw !== undefined ? i.raw : null) +
        '</details></div>';
    }).join('');
    var summary = Array.from(counts.entries()).map(function (e) { return e[0] + ' × ' + e[1]; }).join(' · ');
    box.innerHTML = '<p class="meta">' + esc(summary) + (issues.length > 200 ? ' · zobrazených prvých 200 z ' + issues.length : '') + '</p><div class="issues-list">' + rows + '</div>';
  }
  renderCompareTable();
}

/* ------------------------------------------------------- 17. import referencie */
async function submitReference() {
  var fid = S.selected;
  if (!fid) { toast('Najprv vyber zápas.', 'bad'); return; }
  var textEl = $('#reference-payload');
  var text = (S.refText && S.refText.trim()) ? S.refText : (textEl ? textEl.value : '');
  if (!text.trim()) { toast('Vlož payload alebo vyber súbor.', 'bad'); return; }
  var parsed = null;
  try { parsed = JSON.parse(text); } catch (e) { parsed = null; }
  var chosen = $('#reference-source') ? $('#reference-source').value : '';
  var captured = $('#reference-captured-at') ? num($('#reference-captured-at').value) : null;
  var send = parsed !== null ? parsed : text;
  if (parsed !== null) {
    if (Array.isArray(parsed)) {
      send = { markets: parsed };
      if (chosen) send.source = chosen;
      if (captured) send.captured_at = captured;
    } else if (parsed && typeof parsed === 'object') {
      send = Object.assign({}, parsed);
      if (chosen && !send.source) send.source = chosen;
      if (captured && num(send.captured_at) === null) send.captured_at = captured;
    }
  }
  var status = $('#reference-result');
  status.textContent = 'ukladám…';
  try {
    var res = await api('/api/reference', { method: 'POST', body: { fixture_id: fid, payload: send } });
    var refRes = (res && typeof res === 'object') ? (res.reference || res.evidence || res) : {};
    var src = pick(refRes, ['source', 'reference_source']) || chosen || '? (neznámy zdroj)';
    var markets = pick(refRes, ['markets', 'market_count', 'count']);
    var mkCount = Array.isArray(markets) ? markets.length : num(markets);
    status.textContent = 'uložené: zdroj ' + src + (mkCount !== null ? ' · trhov ' + mkCount : '') + (num(pick(refRes, ['captured_at', 'reference_at'])) ? ' · zachytené ' + agoText(pick(refRes, ['captured_at', 'reference_at'])) : '');
    var ev = $('#reference-evidence');
    if (ev) ev.innerHTML = flatten(res).slice(0, 40).map(function (e) { return '<span class="chip">' + esc(e.path) + ': ' + esc(e.value) + '</span>'; }).join('');
    toast('Referencia uložená pre ' + fid + ' (zdroj ' + src + ')', 'ok');
    S.refText = '';
    if (!document.querySelector('#compare-panel').hidden && String(S.compare.fid) === String(fid)) loadCompare();
    refreshDetailFromSummary();
  } catch (e) {
    status.textContent = 'chyba: ' + e.message;
    toast('Import referencie zlyhal: ' + e.message, 'bad');
  }
}

/* ------------------------------------------------------- 18. Overiť tento zápas (výslovný beh) */
async function verifySelectedFixture() {
  var fid = S.selected;
  if (!fid) { toast('Najprv vyber zápas.', 'bad'); return; }
  var modeSel = $('#detail-verify-mode');
  var mode = modeSel ? String(modeSel.value) : 'OFFLINE';
  if (mode !== 'LIVE' && mode !== 'BROWSER') mode = 'OFFLINE';
  var body = { test: 'parser', mode: mode, max_matches: 1, max_requests: CAPS.max_requests, requests_per_sec: CAPS.rate, fixture_ids: [fid] };
  var st = $('#detail-verify-status');
  if (mode === 'LIVE' && browserSelected()) {
    if (st) st.textContent = 'odmietnuté: browser zdroj je vybraný';
    toast('Priamy LIVE beh je pri vybranom browser zdroji odmietnutý (reštart aplikácie pre natívny LIVE test).', 'bad');
    return;
  }
  if (mode === 'BROWSER' && !browserActive(browserState())) {
    toast('BROWSER overenie: browser zber nebeží – bez lokálnych dát je výsledok INCONCLUSIVE.', null);
  }
  if (mode === 'LIVE') {
    var confirmed = await liveConfirm('parser', body, 'Overenie zápasu ' + fid);
    if (!confirmed) return;
    body.confirm_live = true;
  }
  if (st) st.textContent = 'spúšťam…';
  try {
    var run = await api('/api/runs', { method: 'POST', body: body });
    S.runId = run.id;
    S.runs.set(run.id, run);
    S.verify = { id: run.id, fid: String(fid) };
    if (st) st.textContent = 'beh ' + run.id + ' · ' + (run.status || 'RUNNING');
    toast('Overenie spustené (beh ' + run.id + ', ' + mode + ')', 'ok');
    renderActiveRun();
  } catch (e) {
    if (st) st.textContent = 'zlyhalo: ' + e.message;
    toast('Overenie zlyhalo: ' + e.message, 'bad');
  }
}
/* ------------------------------------------------------- 19. testy a behy */
var TEST_META = {
  discovery: { label: 'Objavovanie', desc: 'Prejde štruktúru športov, kategórií a turnajov a overí, koľko zápasov sa objaví oproti štruktúre.' },
  snapshot: { label: 'Snapshot zápasov', desc: 'Prevezme vzorku zápasov a overí úplnosť prehľadu a detailu (trhy, výsledky, chýbajúce položky).' },
  batching: { label: 'Dávkovanie', desc: 'Overí delenie požiadaviek do dávok a správne párovanie odpovedí na konkrétne zápasy.' },
  parser: { label: 'Parser', desc: 'Skontroluje parsovanie trhov a výsledkov: počty, neznáme typy, duplicity, neplatné kurzy.' },
  websocket: { label: 'WebSocket', desc: 'Overí LIVE kanál: správy, obnovy spojenia a súbeh REST/WS (LIVE websocket má nižší limit vzoriek).' },
  freshness: { label: 'Čerstvosť kurzov', desc: 'Overí vek kurzov a vyradenie stale dát z použiteľných stavov.' },
  browser: { label: 'Browser (WEB_UI referencia)', desc: 'Porovná scraper s importovaným nezávislým snapshotom zobrazenia (WEB_UI / INDEPENDENT_REST).', browser: true },
  e2e: { label: 'End-to-end', desc: 'Kompletný reťazec objavenie → snapshot → parser → porovnanie.' }
};
function capMatches(testId, mode) { return testId === 'websocket' ? CAPS.live_ws_matches : CAPS.max_matches; }
function clampRate(v) {
  var n = num(v);
  if (n === null || !(n > 0)) n = 1;
  if (n > CAPS.rate) n = CAPS.rate;
  if (n < 0.01) n = 0.01;
  return Math.round(n * 1000) / 1000;
}
function modeNoteText(mode) {
  if (mode === 'LIVE') return 'LIVE: beh odošle požiadavky na Fortunu a vyžaduje potvrdenie v dialógu.';
  if (mode === 'BROWSER') {
    return browserActive(browserState())
      ? 'BROWSER: runner nevykonáva žiadne priame požiadavky – vyhodnocuje lokálne zachytené dáta browser zberu.'
      : 'BROWSER: zber nebeží, takže runner nemá čerstvé vstupy; bez zachytených dát je výsledok INCONCLUSIVE.';
  }
  return 'OFFLINE: iba lokálne dáta, žiadna sieť.';
}
function applyModeBadge(el, mode) {
  if (!el) return;
  if (mode === 'LIVE') { el.className = 'pill warn'; el.textContent = 'LIVE – sieť na Fortunu'; }
  else if (mode === 'BROWSER') { el.className = 'pill info'; el.textContent = 'BROWSER – bez priamych požiadaviek'; }
  else { el.className = 'meta'; el.textContent = 'OFFLINE (bez siete)'; }
}
function normalizeCfg(testId, cfg) {
  cfg = (cfg && typeof cfg === 'object') ? cfg : {};
  var mode = (cfg.mode === 'LIVE' || cfg.mode === 'BROWSER') ? cfg.mode : 'OFFLINE';
  return {
    max_matches: clampInt(cfg.max_matches, 1, capMatches(testId, mode), 5),
    max_requests: clampInt(cfg.max_requests, 1, CAPS.max_requests, 100),
    rate: clampRate(cfg.rate),
    mode: mode,
    consent: !!cfg.consent,
    reference_id: cfg.reference_id === undefined || cfg.reference_id === null ? '' : String(cfg.reference_id),
    fixture_ids: cfg.fixture_ids === undefined || cfg.fixture_ids === null ? '' : String(cfg.fixture_ids)
  };
}
function cfgFor(testId) {
  var cfg = S.tests.get(testId);
  if (!cfg) { cfg = normalizeCfg(testId, {}); S.tests.set(testId, cfg); }
  return cfg;
}
function parseIds(text) {
  var out = [];
  String(text || '').split(/[\s,;]+/).forEach(function (part) {
    var v = part.trim();
 if (v && out.indexOf(v) < 0) out.push(v);
  });
  return out;
}
function buildRunBody(testId) {
  var cfg = cfgFor(testId);
  var mode = (cfg.mode === 'LIVE' || cfg.mode === 'BROWSER') ? cfg.mode : 'OFFLINE';
  var cap = capMatches(testId, mode);
  var body = {
    test: testId,
    mode: mode,
    max_matches: clampInt(cfg.max_matches, 1, cap, 5),
    max_requests: clampInt(cfg.max_requests, 1, CAPS.max_requests, 100),
    requests_per_sec: clampRate(cfg.rate),
    fixture_ids: parseIds(cfg.fixture_ids)
  };
  if (body.fixture_ids.length > body.max_matches) {
    if (body.fixture_ids.length <= cap) body.max_matches = body.fixture_ids.length;
    else body.fixture_ids = body.fixture_ids.slice(0, body.max_matches);
  }
  if (cfg.reference_id) body.reference_id = String(cfg.reference_id).trim();
  if (testId === 'browser') body.consent_terms = true;
  return body;
}
function validateRunBody(testId, body) {
  var cap = capMatches(testId, body.mode);
  if (!(body.max_matches >= 1 && body.max_matches <= cap)) return 'max_matches musí byť 1–' + cap + ' (server to vynucuje).';
  if (!(body.max_requests >= 1 && body.max_requests <= CAPS.max_requests)) return 'max_requests musí byť 1–' + CAPS.max_requests + '.';
  if (!(body.requests_per_sec > 0 && body.requests_per_sec <= CAPS.rate)) return 'requests_per_sec musí byť > 0 a ≤ ' + CAPS.rate + '.';
  if (body.fixture_ids.length > body.max_matches) return 'Vzorka má ' + body.fixture_ids.length + ' ID, ale max_matches je ' + body.max_matches + '.';
  return null;
}
function budgetText(testId, body) {
  var maxSec = body.requests_per_sec > 0 ? body.max_requests / body.requests_per_sec : null;
  return 'Najviac ' + body.max_matches + ' vzoriek · najviac ' + body.max_requests + ' požiadaviek · tempo ≤ ' + body.requests_per_sec + '/s' +
    (maxSec ? ' ⇒ pri vyčerpaní limitu HTTP ≈ ' + fmtDuration(maxSec) : '') +
    ' · zápasy: ' + (body.fixture_ids.length ? body.fixture_ids.join(', ') : 'podľa rozsahu testu') +
    (body.mode === 'BROWSER' ? ' · BROWSER: žiadne priame požiadavky, iba lokálne zachytené dáta browser zberu' : '');
}
function limitsLines(testId, body) {
  var out = [];
  out.push('Test: ' + testId + ' · režim: ' + body.mode);
  out.push('Vzorky (max_matches): ' + body.max_matches);
  out.push('Max. požiadaviek (max_requests): ' + body.max_requests);
  out.push('Tempo: ' + body.requests_per_sec + ' req/s ⇒ pri vyčerpaní limitu HTTP ≈ ' + fmtDuration(body.requests_per_sec > 0 ? body.max_requests / body.requests_per_sec : 0));
  out.push('Zápasy (fixture_ids): ' + (body.fixture_ids.length ? body.fixture_ids.join(', ') : 'nevybrané – použije sa rozsah testu'));
  if (body.reference_id) out.push('Referencia (reference_id): ' + body.reference_id);
  if (body.mode === 'BROWSER') {
    out.push('Režim BROWSER: runner nevykonáva priame Fortuna požiadavky; použije lokálne dáta browser zberu (jedna zachytená odpoveď → kontrola parsera).');
    out.push('Ak browser zber nebeží, chýbajú vstupné dáta a výsledok je INCONCLUSIVE; panel nič neotvára v Chrome.');
  } else if (testId === 'browser') {
    out.push('Browser test použije iba importovaný nezávislý snapshot WEB_UI; stránka sa neotvára a bez dôkazu je výsledok INCONCLUSIVE.');
  }
  if (body.mode === 'LIVE' && String((S.state || {}).mode || '').toUpperCase() === 'BROWSER') {
    out.push('Pri vybranom browser zdroji server priamy LIVE beh odmietne (pre samostatný natívny LIVE test treba reštart aplikácie).');
  }
  out.push('Server vynucuje limity: tempo ≤ ' + CAPS.rate + '/s, požiadavky ≤ ' + CAPS.max_requests + ', vzorky ≤ ' + CAPS.max_matches + ' (test websocket vždy ≤ ' + CAPS.live_ws_matches + ').');
  return out;
}
function confirmDialog(opts) {
  opts = opts || {};
  return new Promise(function (resolve) {
    var dlg = $('#live-dialog');
    var lines = opts.lines || [];
    if (!dlg || typeof dlg.showModal !== 'function') {
      resolve(window.confirm([opts.title || 'Potvrdenie', opts.text || ''].concat(lines).join('\n')));
      return;
    }
    var titleEl = $('#live-dialog-title'), textEl = $('#live-dialog-text'), list = $('#live-dialog-summary');
    var checkText = $('#live-confirm-text'), chk = $('#live-confirm-check');
    if (titleEl) titleEl.textContent = opts.title || 'Potvrdenie';
    if (textEl) textEl.textContent = opts.text || '';
    if (checkText) checkText.textContent = opts.checkbox || 'Rozumiem.';
    var confirmBtn = $('#live-dialog-confirm'), cancelBtn = $('#live-dialog-cancel');
    if (confirmBtn) confirmBtn.textContent = opts.button || 'Potvrdiť';
    list.innerHTML = '';
    lines.forEach(function (line) {
      var li = document.createElement('li');
      li.textContent = line;
      list.appendChild(li);
    });
    var done = false;
    chk.checked = false;
    confirmBtn.disabled = true;
    function finish(value) {
      if (done) return;
      done = true;
      chk.onchange = null;
      confirmBtn.onclick = null;
      cancelBtn.onclick = null;
      dlg.onclose = null;
      if (dlg.open) dlg.close();
      resolve(value);
    }
    chk.onchange = function () { confirmBtn.disabled = !chk.checked; };
    confirmBtn.onclick = function () { if (chk.checked) finish(true); };
    cancelBtn.onclick = function () { finish(false); };
    dlg.onclose = function () { finish(false); };
    dlg.showModal();
  });
}
function liveConfirm(testId, body, note) {
  return confirmDialog({
    title: 'Potvrdenie LIVE behu',
    text: 'LIVE režim odošle požiadavky na Fortunu (nie je to lokálna operácia). Skontroluj presné limity:',
    lines: limitsLines(testId, body).concat(note ? [note] : []),
    checkbox: 'Rozumiem, že tento beh bude komunikovať so serverom Fortuny v týchto limitoch.',
    button: 'Spustiť LIVE beh'
  });
}
async function startRun(testId) {
  var cfg = cfgFor(testId);
  if (testId === 'browser' && cfg.mode !== 'BROWSER' && !cfg.consent) {
    toast('Browser test: najprv potvrď použitie importovaného WEB_UI snapshotu v karte testu.', 'bad');
    return;
  }
  var body = buildRunBody(testId);
  var requested = parseIds(cfg.fixture_ids).length;
  if (requested > body.fixture_ids.length) toast('Vzorka skrátená na ' + body.fixture_ids.length + ' ID (limit pre ' + testId + ' je ' + capMatches(testId, body.mode) + ').', 'bad');
  else if (requested && body.max_matches !== cfg.max_matches) toast('max_matches zvýšené na ' + body.max_matches + ' podľa počtu vybraných zápasov.');
  var problem = validateRunBody(testId, body);
  if (problem) { toast('Beh nespustený: ' + problem, 'bad'); return; }
  if (body.mode === 'BROWSER' && !browserActive(browserState())) {
    toast('BROWSER beh: browser zber nebeží – očakávaj INCONCLUSIVE, žiadne priame požiadavky sa nerobia.', null);
  }
  if (body.mode === 'LIVE') {
    if (browserSelected()) {
      toast('Priamy LIVE beh je odmietnutý: browser zdroj je vybraný (reštart aplikácie pre samostatný natívny LIVE test).', 'bad');
      return;
    }
    var ok = await liveConfirm(testId, body);
    if (!ok) return;
    body.confirm_live = true;
  }
  try {
    var run = await api('/api/runs', { method: 'POST', body: body });
    S.runId = run.id;
    S.runs.set(run.id, run);
    S.runData = null;
    S.verify = null;
    toast('Beh spustený: ' + run.id + ' (' + testId + ', ' + body.mode + ')', 'ok');
    renderActiveRun();
    renderRunsList();
    if (String(pick(run, ['status', 'state']) || '').toUpperCase() !== 'RUNNING') loadResults();
  } catch (e) {
    toast('Spustenie testu zlyhalo: ' + e.message, 'bad');
  }
}
async function stopRun(id) {
  if (!id) return;
  try {
    await api('/api/runs/' + encodeURIComponent(id) + '/stop', { method: 'POST' });
    toast('Zastavujem beh ' + id + '…');
  } catch (e) {
    toast('Zastavenie behu ' + id + ' zlyhalo: ' + e.message, 'bad');
  }
}
var RUN_LABELS = {
  status: 'Stav', state: 'Stav', progress: 'Postup (%)', mode: 'Režim', test: 'Test', id: 'ID', name: 'Názov testu',
  markets: 'Trhy', outcomes: 'Výsledky', fixtures: 'Zápasy', matches: 'Zápasy', samples: 'Vzorky',
  http_requests: 'HTTP požiadavky', http_errors: 'HTTP chyby', requests_per_sec: 'Požadované tempo (req/s)',
  requests_per_sec_actual: 'Skutočné tempo (req/s)', retries: 'Retry', duration: 'Trvanie (s)', duration_sec: 'Trvanie (s)',
  started_at: 'Štart', finished_at: 'Koniec', availability: 'Dostupnosť', message: 'Správa',
  error: 'Chyba', stopped: 'Zastavené', reason: 'Dôvod', issues: 'Problémy', checks: 'Kontroly',
  discrepancies: 'Rozdiely', failures: 'Zlyhania', passed: 'Prešlo', failed: 'Zlyhalo', inconclusive: 'Nejednoznačné',
  max_matches: 'Max. vzoriek', max_requests: 'Max. požiadaviek', reference_id: 'Referencia', fixture_ids: 'Zápasy (vzorka)',
  discovery: 'Objavené', tournaments: 'Turnaje', sports: 'Športy', categories: 'Kategórie', stale: 'Stale',
  requests: 'Požiadavky', errors: 'Chyby', warnings: 'Varovania', verdict: 'Verdikt', messages: 'Správy',
  reconnects: 'Obnovy spojenia', ws_messages: 'WS správy', http_status: 'HTTP stav', blocked: 'Blokované',
  queue_size: 'Fronta', active_tabs: 'Aktívne vlastné karty', target_tabs: 'Cieľ vlastných kariet', cycles: 'Cykly',
  completed: 'Dokončené detaily', latency_ms: 'Latencia (ms)', phase: 'Fáza', terminal_reason: 'Terminálny dôvod',
  paired: 'Spárované rozšírenie', extension_id: 'Extension ID', scanner_export_enabled: 'Scanner export',
  owned_tabs: 'Vlastné karty', receiver_epoch: 'Receiver epoch', requests_per_sec: 'Tempo (req/s)'
};
function runLabel(path) {
  var last = String(path || '').split('.').pop();
  return RUN_LABELS[last] || last;
}
function runStatusOf(run) { return String(pick(run, ['status', 'state']) || '?').toUpperCase(); }
function runPanelHtml(run, withStop) {
  var status = runStatusOf(run);
  var cls = status === 'PASS' ? 'ok' : (status === 'FAIL' ? 'bad' : (status === 'RUNNING' || status === 'INCONCLUSIVE' ? 'warn' : 'mut'));
  var progress = num(pick(run, ['progress', 'percent', 'pct']));
  if (progress === null) progress = status === 'RUNNING' ? null : 100;
  var id = run.id === undefined || run.id === null ? '?' : run.id;
  var entries = flatten(run).filter(function (e) {
    return e.path && e.value !== null && e.value !== undefined && typeof e.value !== 'object' && ['id', 'status', 'state', 'progress'].indexOf(e.path) < 0;
  }).slice(0, 30);
  var kvHtml = entries.map(function (e) { return kv(runLabel(e.path), fmtMetricValue(e.path, e.value)); }).join('');
  return '<div class="run STATUS-' + esc(status) + '">' +
    '<div class="row">' +
      '<span class="pill ' + cls + '">' + esc(status) + '</span>' +
      '<span class="chip">' + esc(id) + '</span>' +
      '<span class="chip">test: ' + esc(pick(run, ['test', 'name']) || '?') + '</span>' +
      '<span class="chip">režim: ' + esc(pick(run, ['mode']) || '?') + '</span>' +
      (num(pick(run, ['started_at'])) ? '<span class="meta">štart ' + esc(ago(pick(run, ['started_at']))) + '</span>' : '') +
      (num(pick(run, ['finished_at'])) ? '<span class="meta">koniec ' + esc(ago(pick(run, ['finished_at']))) + '</span>' : '') +
      (withStop && status === 'RUNNING' ? '<button type="button" class="btn danger" data-act="stop-run" data-run="' + esc(id) + '">Zastaviť</button>' : '') +
      '<button type="button" class="btn" data-act="show-results" data-run="' + esc(id) + '">Výsledky</button>' +
      '<button type="button" class="btn" data-act="show-metrics" data-run="' + esc(id) + '">Metriky</button>' +
    '</div>' +
    (progress !== null ? '<div class="bar2" role="progressbar" aria-valuenow="' + esc(Math.round(progress)) + '" aria-valuemin="0" aria-valuemax="100"><i style="width:' + esc(Math.max(0, Math.min(100, progress))) + '%"></i></div>' : '<div class="bar2"><i style="width:15%"></i></div>') +
    (kvHtml ? '<div class="kv">' + kvHtml + '</div>' : '') +
    '<details><summary class="meta">celý beh (raw)</summary>' + renderValue(run) + '</details>' +
    '</div>';
}
function buildTestCard(test) {
  var id = String(test.id === undefined ? test : test.id);
  var meta = TEST_META[id] || {};
  var cfg = cfgFor(id);
  var cap = capMatches(id, cfg.mode);
  var title = meta.label ? (esc(meta.label) + (test.name ? ' <span class="meta">(' + esc(test.name) + ')</span>' : '')) : esc(test.name || id);
  var last = latestRunFor(id);
  var lastStatus = last ? runStatusOf(last) : null;
  var statusCls = lastStatus === 'PASS' ? 'ok' : (lastStatus === 'FAIL' ? 'bad' : (lastStatus === 'RUNNING' || lastStatus === 'INCONCLUSIVE' ? 'warn' : 'mut'));
  var el = document.createElement('article');
  el.className = 'test-card';
  el.setAttribute('data-test', id);
  el.innerHTML =
    '<h3>' + title + ' <span class="pill ' + statusCls + '" data-act-role="status">' + esc(lastStatus || 'bez behu') + '</span></h3>' +
    '<p class="meta">' + esc(meta.desc || 'Test bez lokálneho popisu – správanie určuje runner podľa ID „' + id + '".') + '</p>' +
    (meta.browser ? '<p class="meta small">Používa iba importovaný nezávislý snapshot (WEB_UI / INDEPENDENT_REST). Nič sa neotvára automaticky; bez importovaného dôkazu je výsledok INCONCLUSIVE.</p>' : '') +
    '<div class="cfg">' +
      '<label for="test-max_matches-' + esc(id) + '">Max. vzoriek (max_matches)</label><input id="test-max_matches-' + esc(id) + '" type="number" class="test-max-matches" min="1" max="' + esc(cap) + '" step="1" value="' + esc(cfg.max_matches) + '">' +
      '<label for="test-max_requests-' + esc(id) + '">Max. požiadaviek (max_requests)</label><input id="test-max_requests-' + esc(id) + '" type="number" class="test-max-requests" min="1" max="' + esc(CAPS.max_requests) + '" step="1" value="' + esc(cfg.max_requests) + '">' +
      '<label for="test-rate-' + esc(id) + '">Tempo (req/s, max ' + esc(CAPS.rate) + ')</label><input id="test-rate-' + esc(id) + '" type="number" class="test-rate" min="0.01" max="' + esc(CAPS.rate) + '" step="0.1" value="' + esc(cfg.rate) + '">' +
      '<label for="test-mode-' + esc(id) + '">Režim</label><select id="test-mode-' + esc(id) + '" class="test-mode"><option value="OFFLINE"' + (cfg.mode === 'OFFLINE' ? ' selected' : '') + '>OFFLINE</option><option value="LIVE"' + (cfg.mode === 'LIVE' ? ' selected' : '') + '>LIVE</option><option value="BROWSER"' + (cfg.mode === 'BROWSER' ? ' selected' : '') + '>BROWSER (bez priamych požiadaviek)</option></select>' +
    '</div>' +
    '<p class="meta small" data-act-role="mode-note">' + esc(modeNoteText(cfg.mode)) + '</p>' +
    '<label for="test-fixtures-' + esc(id) + '">ID zápasov (čiarkou; prázdne = rozsah testu)</label>' +
    '<textarea id="test-fixtures-' + esc(id) + '" class="test-fixture-ids" spellcheck="false">' + esc(cfg.fixture_ids) + '</textarea>' +
    '<div class="row"><button type="button" class="btn" data-act="add-fixture" data-test="' + esc(id) + '">Pridať vybraný zápas</button><span class="meta">vybraný: <span data-act-role="selected">' + esc(S.selected || '–') + '</span></span></div>' +
    '<label for="test-ref-' + esc(id) + '">reference_id (voliteľné, pre porovnanie s uloženou referenciou)</label>' +
    '<input id="test-ref-' + esc(id) + '" class="test-reference-id" value="' + esc(cfg.reference_id) + '" placeholder="ID referencie zo servera">' +
    (meta.browser ? '<label class="check"><input type="checkbox" class="test-consent"' + (cfg.consent ? ' checked' : '') + '> Mám importovaný WEB_UI snapshot a chápem, že bez dôkazu je výsledok INCONCLUSIVE</label>' : '') +
    '<div class="row"><button type="button" class="btn primary" data-act="run" data-test="' + esc(id) + '">Spustiť test</button><span data-act-role="mode-badge"></span></div>' +
    '<p class="meta small" data-act-role="budget">' + esc(budgetText(id, buildRunBody(id))) + '</p>' +
    '<p class="meta small" data-act-role="last">posledný beh: ' + esc(lastRunText(id)) + '</p>';
  applyModeBadge($('[data-act-role="mode-badge"]', el), cfg.mode);
  return el;
}
function latestRunFor(testId) {
  var list = runs().filter(function (r) { return String(pick(r, ['test', 'name']) || '') === testId; });
  return list.length ? list[0] : null;
}
function lastRunText(testId) {
  var r = latestRunFor(testId);
  if (!r) return 'žiadny';
  var status = runStatusOf(r);
  var parts = [status];
  var progress = num(pick(r, ['progress', 'percent']));
  if (progress !== null) parts.push(progress + ' %');
  ['markets', 'outcomes', 'http_requests', 'retries'].forEach(function (k) {
    var v = num(r[k]);
    if (v !== null) parts.push(runLabel(k).toLowerCase() + ' ' + v);
  });
  var dur = num(pick(r, ['duration_sec']));
  if (dur !== null) parts.push('trvanie ' + fmtDuration(dur));
  var err = pick(r, ['error', 'reason']);
  if (status === 'FAIL' && err) parts.push('chyba: ' + err);
  return parts.join(' · ');
}
function renderTests() {
  var box = $('#test-cards');
  if (!box) return;
  var tests = (S.state && Array.isArray(S.state.tests)) ? S.state.tests : [];
  $('#tests-count').textContent = tests.length ? '(' + tests.length + ' testov)' : '(server neposlal testy)';
  tests.forEach(function (t) { var id = String(t.id === undefined ? t : t.id); if (!S.tests.has(id)) S.tests.set(id, normalizeCfg(id, {})); });
  keyed(box, tests, {
    key: function (t) { return String(t.id === undefined ? t : t.id); },
    sig: function (t) {
      var id = String(t.id === undefined ? t : t.id);
      return [id, t.name, lastRunText(id), S.selected || ''].join('|');
    },
    build: buildTestCard
  });
  var lastBox = $('#runs-count');
  if (lastBox) lastBox.textContent = '(' + runs().length + ' behov)';
}
function syncCardFromInputs(card) {
  var id = card.getAttribute('data-test');
  var cfg = cfgFor(id);
  var before = JSON.stringify(cfg);
  var mi = $('.test-max-matches', card), mr = $('.test-max-requests', card), rt = $('.test-rate', card), md = $('.test-mode', card);
  cfg.mode = md && (md.value === 'LIVE' || md.value === 'BROWSER') ? md.value : 'OFFLINE';
  var cap = capMatches(id, cfg.mode);
  cfg.max_matches = clampInt(mi ? mi.value : cfg.max_matches, 0, cap, 5);
  cfg.max_requests = clampInt(mr ? mr.value : cfg.max_requests, 0, CAPS.max_requests, 100);
  cfg.rate = clampRate(rt ? rt.value : cfg.rate);
  var fx = $('.test-fixture-ids', card);
  if (fx) cfg.fixture_ids = fx.value;
  var rf = $('.test-reference-id', card);
  if (rf) cfg.reference_id = rf.value;
  var cs = $('.test-consent', card);
  if (cs) cfg.consent = cs.checked;
  if (mi) { mi.max = String(cap); if (String(cfg.max_matches) !== String(mi.value)) mi.value = String(cfg.max_matches); }
  if (mr && String(cfg.max_requests) !== String(mr.value)) mr.value = String(cfg.max_requests);
  if (rt && String(cfg.rate) !== String(rt.value)) rt.value = String(cfg.rate);
  var budget = $('[data-act-role="budget"]', card);
  if (budget) budget.textContent = budgetText(id, buildRunBody(id));
  var sel = $('[data-act-role="selected"]', card);
  if (sel) sel.textContent = S.selected || '–';
  var modeNote = $('[data-act-role="mode-note"]', card);
  if (modeNote) modeNote.textContent = modeNoteText(cfg.mode);
  applyModeBadge($('[data-act-role="mode-badge"]', card), cfg.mode);
  if (before !== JSON.stringify(cfg)) savePrefs();
  if (id === 'websocket' && cfg.mode === 'LIVE' && cap === CAPS.live_ws_matches) {
    var note = $('[data-act-role="budget"]', card);
    if (note && note.textContent.indexOf('websocket') < 0) note.textContent += ' (websocket LIVE: max ' + CAPS.live_ws_matches + ' vzoriek)';
  }
}
async function refreshActiveRun() {
  var run = S.runData || (S.runId ? S.runs.get(S.runId) : null);
  if (!run) return;
  if (runStatusOf(run) !== 'RUNNING') return;
  try {
    S.pollBusyRun = true;
    var fresh = await api('/api/runs/' + encodeURIComponent(run.id));
    var was = runStatusOf(run);
    S.runData = fresh;
    S.runs.set(fresh.id, fresh);
    renderActiveRun();
    if (S.verify && String(S.verify.id) === String(fresh.id)) {
      var vst = $('#detail-verify-status');
      if (vst) vst.textContent = 'beh ' + fresh.id + ' · ' + runStatusOf(fresh);
    }
    if (runStatusOf(fresh) !== 'RUNNING' && was === 'RUNNING') onRunFinished(fresh);
  } catch (e) {
    S.runError = e.message;
    renderActiveRun();
  } finally {
    S.pollBusyRun = false;
  }
}
function onRunFinished(run) {
  var status = runStatusOf(run);
  toast('Beh ' + run.id + ' dokončený: ' + status, status === 'FAIL' ? 'bad' : 'ok');
  var st = $('#detail-verify-status');
  if (S.verify && String(S.verify.id) === String(run.id)) {
    if (st) st.textContent = 'beh ' + run.id + ': ' + status;
    if (String(S.verify.fid) === String(S.selected)) {
      S.bundleSig = '';
      loadBundle(S.selected);
      var panel = $('#compare-panel');
      if (panel && !panel.hidden) loadCompare();
      else toast('Beh dokončený – klikni na „Porovnať s referenciou“ pre tabuľku scraper vs. referencia.', null);
    }
    S.verify = null;
  }
  renderRunsList();
  renderActiveRun();
  loadResults(true);
}
function renderActiveRun() {
  var box = $('#active-run');
  if (!box) return;
  var run = S.runData || (S.runId ? S.runs.get(S.runId) : null);
  if (!run) {
    var running = runs().filter(function (r) { return runStatusOf(r) === 'RUNNING'; });
    run = running.length ? running[0] : null;
    if (run) S.runId = run.id;
  }
  if (!run) { box.innerHTML = '<p class="empty">Žiadny spustený ani nedávny beh. Vyber test nižšie a spusti ho.</p>'; return; }
  box.innerHTML = runPanelHtml(run, true) + (S.runError ? '<p class="meta">Chyba obnovy behu: ' + esc(S.runError) + '</p>' : '');
}
function renderRunsList() {
  var box = $('#runs-list');
  if (!box) return;
  var list = runs();
  var counter = $('#runs-count');
  if (counter) counter.textContent = '(' + list.length + ' behov)';
  keyed(box, list, {
    key: function (r) { return String(r.id); },
    sig: function (r) { return sigOf(r); },
    build: function (r) { var el = document.createElement('div'); el.innerHTML = runPanelHtml(r, true); return el; }
  });
  if (!list.length) { box.innerHTML = '<p class="empty">Žiadne behy. Spusti test vyššie – beh sa ukladá do oddeleného úložiska a zostane po reštarte.</p>'; return; }
  var empty = $('.empty', box);
  if (empty) empty.remove();
}
/* ------------------------------------------------------- 20. Validation Results */
function renderResultsRunOptions() {
  var sel = $('#results-run');
  if (!sel) return;
  var list = runs();
  var browser = browserState();
  var browserRun = (browser && browser.run_id) ? String(browser.run_id) : '';
  var sig = list.map(function (r) { return String(r.id) + ':' + runStatusOf(r) + ':' + String(pick(r, ['test', 'name']) || ''); }).join(',') + '|browser:' + browserRun;
  if (sel.__sig !== sig) {
    sel.__sig = sig;
    var current = sel.value;
    sel.innerHTML = '<option value="">všetky behy</option>' +
      (browserRun ? '<option value="' + esc(browserRun) + '">' + esc(browserRun) + ' · browser zber · ' + esc(browserPhase(browser)) + '</option>' : '') +
      list.map(function (r) {
        return '<option value="' + esc(String(r.id)) + '">' + esc(String(r.id)) + ' · ' + esc(pick(r, ['test', 'name']) || '?') + ' · ' + esc(runStatusOf(r)) + '</option>';
      }).join('');
    var known = current && (current === browserRun || list.some(function (r) { return String(r.id) === current; }));
    sel.value = known ? current : (S.results.run_id || '');
  }
  S.results.run_id = sel.value || '';
}
async function loadResults(force) {
  var p = S.results;
  if (p.loading) return;
  if (p.loaded && force !== true) { renderResults(); return; }
  p.loading = true;
  var qs = new URLSearchParams();
  if (p.run_id) qs.set('run_id', p.run_id);
  if (p.errors_only) qs.set('errors_only', '1');
  try {
    var r = await api('/api/results' + (qs.toString() ? '?' + qs.toString() : ''));
    p.items = Array.isArray(r.items) ? r.items : [];
    p.loaded = true;
    p.error = null;
    p.page = 0;
    renderResults();
  } catch (e) {
    p.items = [];
    p.error = e.message;
    renderResults();
    toast('Výsledky: ' + e.message, 'bad');
  } finally {
    p.loading = false;
  }
}
function resultSearchText(i) {
  if (!i || typeof i !== 'object') return '';
  return norm([i.type, i.severity, i.status, i.fixture_id, i.match, i.sport, i.tournament, i.market_id, i.outcome_id, i.reference_source].filter(Boolean).join(' '));
}
function filteredResults() {
  var p = S.results, q = norm(String(p.q || '').trim());
  return p.items.filter(function (i) {
    if (p.severity && String((i && i.severity) || '') !== p.severity) return false;
    if (p.type && String((i && i.type) || '') !== p.type) return false;
    if (q && resultSearchText(i).indexOf(q) < 0) return false;
    return true;
  });
}
function renderResults() {
  var box = $('#results-list');
  if (!box) return;
  var p = S.results;
  var all = p.items;
  var types = Array.from(new Set(all.map(function (i) { return String((i && i.type) || '?'); }))).sort();
  var sel = $('#results-type');
  if (sel && sel.__sig !== types.join(',')) {
    sel.__sig = types.join(',');
    sel.innerHTML = '<option value="">všetky</option>' + types.map(function (t) { return '<option value="' + esc(t) + '">' + esc(t) + '</option>'; }).join('');
    sel.value = types.indexOf(p.type) >= 0 ? p.type : '';
    p.type = sel.value;
  }
  var list = filteredResults();
  var pages = Math.max(1, Math.ceil(list.length / p.pageSize));
  if (p.page >= pages) p.page = pages - 1;
  if (p.page < 0) p.page = 0;
  var slice = list.slice(p.page * p.pageSize, p.page * p.pageSize + p.pageSize);
  var summary = 'beh: ' + (p.run_id || 'všetky') + ' · ' + (p.errors_only ? 'iba chyby (server filter)' : 'všetky závažnosti') + ' · záznamov ' + list.length + ' z ' + all.length + (p.error ? ' · chyba: ' + p.error : '') + (p.loading ? ' · načítavam…' : '');
  $('#results-count').textContent = summary;
  if (!list.length) {
    box.innerHTML = '';
    $('#results-empty').hidden = false;
  } else {
    $('#results-empty').hidden = true;
    box.innerHTML = slice.map(function (i) {
      var sev = String((i && i.severity) || '?');
      var link = safeUrl(i && i.link);
      var fid = pick(i, ['fixture_id', 'match_id']);
      return '<div class="issue"><div class="hd">' +
        '<span class="pill ' + (sev === 'error' ? 'bad' : (sev === 'warning' ? 'warn' : 'mut')) + '">' + esc(sev) + '</span>' +
        '<span class="pill ' + (String(i && i.status) === 'FAIL' ? 'bad' : 'warn') + '">' + esc((i && i.status) || '?') + '</span>' +
        '<b>' + esc((i && i.type) || '?') + '</b>' +
        '<span class="meta">' + esc([i && i.match, i && i.sport, i && i.tournament].filter(Boolean).join(' · ')) + '</span>' +
        '<span class="chip">beh ' + esc((i && (i.run_id || i.run)) || p.run_id || '?') + '</span>' +
        (fid ? '<button type="button" class="btn" data-act="open-fixture" data-fid="' + esc(fid) + '">Otvoriť zápas</button>' : '') +
        (link ? ' <a href="' + esc(link) + '" target="_blank" rel="noopener">Fortuna ↗</a>' : '') +
        '<button type="button" class="btn" data-act="compare-fixture" data-fid="' + esc(fid || '') + '">Porovnať</button>' +
        '</div>' +
        '<details><summary class="meta">payload a raw dôkaz</summary>' +
          '<div class="kv">' + kv('fixture', fid ? fid : null) + kv('market_id', i && i.market_id !== undefined ? i.market_id : null) + kv('outcome_id', i && i.outcome_id !== undefined ? i.outcome_id : null) + kv('expected', i && i.expected !== undefined ? i.expected : null) + kv('actual', i && i.actual !== undefined ? i.actual : null) + kv('absolute_difference', i && i.absolute_difference !== undefined ? i.absolute_difference : null) + kv('reference_source', i && i.reference_source !== undefined ? i.reference_source : null) + '</div>' +
          '<h5>raw</h5>' + renderValue(i && i.raw !== undefined ? i.raw : i) +
        '</details></div>';
    }).join('');
  }
  $('#results-page-info').textContent = 'strana ' + (p.page + 1) + ' / ' + pages + (list.length > p.pageSize ? ' · zobrazujem ' + slice.length : '');
  $('#results-prev').disabled = p.page <= 0;
  $('#results-next').disabled = p.page >= pages - 1;
}
function exportResults(format) {
  var qs = new URLSearchParams();
  qs.set('format', format);
  if (S.results.run_id) qs.set('run_id', S.results.run_id);
  var a = document.createElement('a');
  a.href = '/api/export?' + qs.toString();
  a.rel = 'noopener';
  document.body.appendChild(a);
  a.click();
  a.remove();
  toast('Export ' + String(format).toUpperCase() + (S.results.run_id ? ' (beh ' + S.results.run_id + ')' : ' (všetky behy)') + ' spustený…');
}

/* ------------------------------------------------------- 21. Metriky a porovnanie behov */
var METRIC_CARDS = [
  { label: 'Pokrytie – discovery', paths: [['coverage_rates', 'discovery_coverage']], kind: 'fraction' },
  { label: 'Pokrytie – overview', paths: [['coverage_rates', 'overview_coverage']], kind: 'fraction' },
  { label: 'Pokrytie – plný detail', paths: [['coverage_rates', 'full_detail_coverage']], kind: 'fraction' },
  { label: 'Pokrytie – čerstvé dáta', paths: [['coverage_rates', 'fresh_detail_coverage']], kind: 'fraction' },
  { label: 'Vek dát p50', paths: [['data_age_sec', 'p50']], kind: 'sec' },
  { label: 'Vek dát p95', paths: [['data_age_sec', 'p95']], kind: 'sec' },
  { label: 'Vek dát p99', paths: [['data_age_sec', 'p99']], kind: 'sec' },
  { label: 'Latencia odpovedí p50', paths: [['http', 'latency_ms', 'p50']], kind: 'latency' },
  { label: 'Latencia odpovedí p95', paths: [['http', 'latency_ms', 'p95']], kind: 'latency' },
  { label: 'Latencia odpovedí p99', paths: [['http', 'latency_ms', 'p99']], kind: 'latency' },
  { label: 'HTTP tempo / s', paths: [['http', 'requests_per_sec_actual']], kind: 'num' },
  { label: 'HTTP chyby', paths: [['http', 'http_errors']], kind: 'num' },
  { label: 'WS správy / min', paths: [['ws', 'messages_per_minute']], kind: 'num' },
  { label: 'WS sledované zápasy', paths: [['ws', 'tracked']], kind: 'num' },
  { label: 'WS obnovy spojenia', paths: [['ws', 'reconnects']], kind: 'num' },
  { label: 'Špičková pamäť procesu', paths: [['memory_peak_bytes']], kind: 'bytes' },
  { label: 'Rast pokrytia / min', paths: [['coverage_growth_per_min']], kind: 'num' },
  { label: 'Zápasy v zdroji', paths: [['fixtures']], kind: 'num' },
  { label: 'Trhy v zdroji', paths: [['markets']], kind: 'num' },
  { label: 'Výsledky v zdroji', paths: [['outcomes']], kind: 'num' }
];
function metricDisplayKind(value, fallback) {
  if (fallback === 'fraction') return 'fraction';
  if (typeof value === 'object' && value !== null) return 'fraction';
  return fallback;
}
function fmtMetricCardValue(kind, value, pathKey) {
  if (value === undefined) return '–';
  if (kind === 'fraction') { var ff = fmtFraction(value); if (ff !== '–') return ff; }
  if (value && typeof value === 'object') {
    var f = fmtFraction(value);
    if (f !== '–') return f;
    var parts = [];
    Object.keys(value).slice(0, 6).forEach(function (k) { var n = num(value[k]); if (n !== null) parts.push(k + ' ' + n); });
    if (parts.length) return parts.join(' · ');
    return '–';
  }
  if (kind === 'sec') return fmtSec(value);
  if (kind === 'bytes') return fmtBytes(value);
  if (kind === 'latency') return (pathKey && pathKey.indexOf('ms') >= 0) ? (fmtNum(value) + ' ms') : fmtSec(value);
  return fmtNum(value);
}
function renderMetrics() {
  var cards = $('#metrics-cards');
  if (!cards) return;
  var m = S.state ? S.state.metrics : null;
  var sig = m ? JSON.stringify(sigOf(m)) : 'bez metrík';
  if (sig === S.metricsSig) { renderRunsCompareSelect(); return; }
  S.metricsSig = sig;
  var at = $('#metrics-at');
  if (at) at.textContent = m ? ('z /api/state · ' + ago(S.stateAt)) : 'server neposlal metriky';
  if (!m || typeof m !== 'object') {
    cards.innerHTML = '<p class="empty">Metriky sa nenačítali (chýbajú v /api/state).</p>';
    $('#metrics-sections').innerHTML = '';
    $('#metrics-raw').textContent = '–';
    renderRunsCompareSelect();
    return;
  }
  cards.innerHTML = METRIC_CARDS.map(function (spec) {
    var hit = pickPathHit(m, spec.paths);
    var value = hit ? hit.value : undefined;
    var kind = metricDisplayKind(value, spec.kind);
    var shown = fmtMetricCardValue(kind, value, hit ? hit.path.join('.') : '');
    var found = value !== undefined;
    var note = found && value && typeof value === 'object' && value.scope ? value.scope : (found ? hit.path.join('.') : 'zatiaľ nemerané');
    return '<div class="card" style="margin:0"><div class="k">' + esc(spec.label) + '</div><div class="v">' + esc(shown) + '</div><div class="k">' + esc(note) + '</div></div>';
  }).join('');
  var groups = new Map();
  flatten(m).forEach(function (e) {
    var head = String(e.path || '').split('.')[0] || '(koreň)';
    if (!groups.has(head)) groups.set(head, []);
    groups.get(head).push(e);
  });
  var sections = Array.from(groups.keys()).sort().map(function (k) {
    var rows = groups.get(k).slice(0, 200);
    var body = rows.map(function (e) { return kv(e.path, fmtMetricValue(e.path, e.value)); }).join('');
    var more = groups.get(k).length > rows.length ? '<p class="meta">…ďalších ' + (groups.get(k).length - rows.length) + ' metrík (pozri raw JSON)</p>' : '';
    return '<details open><summary>Skupina: ' + esc(k) + ' (' + groups.get(k).length + ')</summary><div class="kv">' + body + '</div>' + more + '</details>';
  }).join('');
  $('#metrics-sections').innerHTML = sections || '<p class="meta">Metriky neobsahujú číselné hodnoty.</p>';
  $('#metrics-raw').textContent = JSON.stringify(m, null, 2);
  renderRunsCompareSelect();
}
function metricMapOf(item) {
  var src = (item && typeof item.metrics === 'object' && item.metrics !== null) ? item.metrics : item;
  var map = new Map();
  flatten(src).forEach(function (e) {
    var last = String(e.path || '').split('.').pop();
    if (['id', 'run_id', 'test', 'mode', 'status', 'started_at', 'finished_at', 'label'].indexOf(last) >= 0) return;
    map.set(e.path, e.value);
  });
  return map;
}
function renderRunsCompareSelect() {
  var box = $('#runs-compare-select');
  if (!box) return;
  var list = runs();
  var sig = list.map(function (r) { return String(r.id) + ':' + runStatusOf(r) + ':' + String(pick(r, ['test', 'name']) || ''); }).join(',');
  if (box.__sig === sig) return;
  box.__sig = sig;
  box.innerHTML = list.length ? list.map(function (r) {
    var id = String(r.id);
    var checked = S.runsCompare.ids.indexOf(id) >= 0 ? ' checked' : '';
    return '<label><input type="checkbox" data-run="' + esc(id) + '"' + checked + '> ' + esc(id) + ' · ' + esc(pick(r, ['test', 'name']) || '?') + ' · ' + esc(runStatusOf(r)) + (num(pick(r, ['started_at'])) ? ' · ' + esc(ago(pick(r, ['started_at']))) : '') + '</label>';
  }).join('') : '<span class="meta">Žiadne behy na porovnanie.</span>';
}
async function compareRuns() {
  var ids = S.runsCompare.ids.slice(0, 8);
  var st = $('#runs-compare-status');
  if (!ids.length) { toast('Vyber aspoň dva behy na porovnanie.', 'bad'); return; }
  st.textContent = 'načítavam…';
  try {
    var data = await api('/api/runs/compare?ids=' + encodeURIComponent(ids.join(',')));
    S.runsCompare.data = data;
    renderRunsCompare();
  } catch (e) {
    S.runsCompare.data = null;
    st.textContent = 'chyba: ' + e.message;
    $('#runs-compare-table').innerHTML = '<p class="empty">Porovnanie behov sa nepodarilo: ' + esc(e.message) + '</p>';
    toast('Porovnanie behov: ' + e.message, 'bad');
  }
}
function renderRunsCompare() {
  var box = $('#runs-compare-table');
  var st = $('#runs-compare-status');
  if (!box) return;
  var data = S.runsCompare.data;
  if (!data) return;
  var items = Array.isArray(data) ? data : (Array.isArray(data.items) ? data.items : (Array.isArray(data.runs) ? data.runs : null));
  if (!items && typeof data === 'object') {
    items = Object.keys(data).map(function (k) {
      var v = data[k];
      return (v && typeof v === 'object') ? Object.assign({ id: k }, v) : { id: k, value: v };
    });
  }
  if (!items || !items.length) { box.innerHTML = '<p class="empty">Server neposlal porovnateľné metriky pre vybrané behy.</p>'; st.textContent = '–'; return; }
  var cols = items.map(function (it, i) { return { id: String(pick(it, ['id', 'run_id']) || ('#' + (i + 1))), map: metricMapOf(it) }; });
  var paths = [];
  cols.forEach(function (col) { col.map.forEach(function (v, k) { if (paths.indexOf(k) < 0) paths.push(k); }); });
  paths.sort();
  var truncated = false;
  if (paths.length > 300) { paths = paths.slice(0, 300); truncated = true; }
  var head = '<tr><th>Metrika</th>' + cols.map(function (c) { return '<th class="num">' + esc(c.id) + '</th>'; }).join('') + '<th class="num">Δ prvý → posledný</th></tr>';
  var body = paths.map(function (p) {
    var nums = cols.map(function (c) { return num(c.map.get(p)); });
    var first = nums[0], last = nums[nums.length - 1];
    var delta = (nums.length > 1 && first !== null && last !== null) ? (last - first) : null;
    var pct = (delta !== null && first) ? (delta / first) * 100 : null;
    return '<tr><td class="mono">' + esc(p) + '</td>' + cols.map(function (c) {
      var raw = c.map.get(p);
      return '<td class="num">' + (raw === undefined ? '<span class="meta">–</span>' : esc(fmtMetricValue(p, raw))) + '</td>';
    }).join('') + '<td class="num">' + (delta === null ? '<span class="meta">–</span>' : esc(fmtMetricValue(p, delta)) + (pct !== null ? ' (' + esc(fmtPct(pct, 1)) + ')' : '')) + '</td></tr>';
  }).join('');
  box.innerHTML = '<table><thead>' + head + '</thead><tbody>' + body + '</tbody></table>';
  st.textContent = 'metrík: ' + paths.length + (truncated ? ' (prvých 300)' : '') + ' · behov: ' + cols.length;
}
/* ------------------------------------------------------- 22. browser zber: párovanie, riadenie, pokrytie */
var BROWSER_PHASES = { UNPAIRED: 'nepárované', READY: 'pripravené', STARTING: 'spúšťa sa', RUNNING: 'beží', PAUSED: 'pozastavené', STOPPED: 'zastavené', ERROR: 'chyba' };
/* Rozsahy sú serverové limity (browser_source.settings_for); panel ich iba zrkadlí a klampuje pred odoslaním. */
var BROWSER_LIMITS = {
  initial_tabs: { min: 1, max: 32, int: true, fallback: 2 },
  max_tabs: { min: 1, max: 32, int: true, fallback: 8 },
  min_navigation_sec: { min: 0.25, max: 60, int: false, fallback: 2 },
  detail_timeout_sec: { min: 5, max: 300, int: false, fallback: 45 },
  cycle_sec: { min: 5, max: 86400, int: false, fallback: 1800 },
  http_stop_threshold: { min: 0, max: 1000000, int: true, fallback: 0 }
};
var BROWSER_INPUT_IDS = {
  initial_tabs: '#browser-set-initial-tabs', max_tabs: '#browser-set-max-tabs',
  min_navigation_sec: '#browser-set-min-navigation',
  detail_timeout_sec: '#browser-set-timeout', cycle_sec: '#browser-set-cycle',
  http_stop_threshold: '#browser-set-http-threshold'
};
/* Token žije iba v tejto premennej a v poli na skopírovanie – nikdy v S, v exporte ani v logoch. */
var BROWSER_TOKEN = { value: '', extension_id: '' };
var BROWSER_ISSUE_CAP = 200;
var BROWSER_TAB_CAP = 64;
var BROWSER_CONTROL_HINT = 'Nastavenia vynucuje server; rozsahy v popisoch sú jeho limity.';

function browserState() {
  return (S.state && S.state.browser && typeof S.state.browser === 'object') ? S.state.browser : null;
}
function browserPhase(b) { return String(pick(b || {}, ['state']) || 'UNPAIRED').toUpperCase(); }
function browserActive(b) {
  var phase = browserPhase(b);
  return phase === 'STARTING' || phase === 'RUNNING' || phase === 'PAUSED';
}
function browserConnected(b) { return !!(b && b.paired); }
function browserSelected() { return String((S.state || {}).mode || '').toUpperCase() === 'BROWSER'; }
function setText(sel, value) {
  var el = $(sel);
  if (el) el.textContent = String(value === null || value === undefined ? '' : value);
}
function agoCell(sel, value) {
  var el = $(sel);
  if (!el) return;
  var n = num(value);
  if (!n) { el.textContent = '–'; el.removeAttribute('data-ts'); el.removeAttribute('data-ts-prefix'); el.removeAttribute('title'); return; }
  el.setAttribute('data-ts', String(n));
  el.setAttribute('data-ts-prefix', '');
  el.setAttribute('title', fmtTs(n));
  el.textContent = ago(n);
}
function browserInputs() {
  var out = {};
  Object.keys(BROWSER_INPUT_IDS).forEach(function (key) { out[key] = $(BROWSER_INPUT_IDS[key]); });
  return out;
}
function browserKeyOfInput(el) {
  if (!el) return null;
  if (el === $('#browser-set-adaptive')) return 'adaptive';
  var keys = Object.keys(BROWSER_INPUT_IDS);
  for (var i = 0; i < keys.length; i++) if ($(BROWSER_INPUT_IDS[keys[i]]) === el) return keys[i];
  return null;
}
function clampNumber(value, spec, fallback) {
  var n = num(value);
  if (n === null) n = fallback;
  if (spec.int) n = Math.round(n);
  if (n < spec.min) n = spec.min;
  if (n > spec.max) n = spec.max;
  return n;
}
function browserSettingsFromInputs() {
  var inputs = browserInputs(), adaptive = $('#browser-set-adaptive'), out = {};
  Object.keys(BROWSER_LIMITS).forEach(function (key) {
    var el = inputs[key];
    out[key] = clampNumber(el ? el.value : null, BROWSER_LIMITS[key], BROWSER_LIMITS[key].fallback);
  });
  out.adaptive = !!(adaptive && adaptive.checked);
  if (out.initial_tabs > out.max_tabs) out.initial_tabs = out.max_tabs;
  return out;
}
function syncBrowserInputs(settings) {
  if (!settings || typeof settings !== 'object') return;
  var inputs = browserInputs(), adaptive = $('#browser-set-adaptive');
  if (adaptive && !S.browser.dirty.has('adaptive') && document.activeElement !== adaptive) {
    adaptive.checked = settings.adaptive !== false;
  }
  Object.keys(BROWSER_LIMITS).forEach(function (key) {
    var el = inputs[key], spec = BROWSER_LIMITS[key];
    if (!el || S.browser.dirty.has(key) || document.activeElement === el) return;
    if (num(settings[key]) === null) return;
    var value = clampNumber(settings[key], spec, spec.fallback);
    if (String(value) !== String(el.value)) el.value = String(value);
  });
}
function updateBrowserEstimate() {
  var s = browserSettingsFromInputs();
  var parts = [];
  parts.push(s.adaptive ? ('karty ' + s.initial_tabs + ' → max ' + s.max_tabs + ' (adaptívne)') : ('karty ' + s.initial_tabs + ' (bez adaptácie, max ' + s.max_tabs + ')'));
  parts.push('HTTP stop-prah: ' + (s.http_stop_threshold ? String(s.http_stop_threshold) : 'vypnutý'));
  parts.push('pauza kola hľadania ' + fmtDuration(s.cycle_sec));
  parts.push('navigácia ≥ ' + fmtSec(s.min_navigation_sec) + ', timeout stránky ' + fmtDuration(s.detail_timeout_sec));
  setText('#browser-estimate', 'Tento štart: ' + parts.join(' · '));
}
function initBrowserInputs() {
  var inputs = browserInputs(), adaptive = $('#browser-set-adaptive');
  if (adaptive) adaptive.checked = true;
  Object.keys(BROWSER_LIMITS).forEach(function (key) {
    var el = inputs[key];
    if (el && el.value === '') el.value = String(BROWSER_LIMITS[key].fallback);
  });
  updateBrowserEstimate();
}
function browserNote(text, bad) {
  S.browser.note = String(text || '');
  S.browser.noteBad = !!bad;
  var el = $('#browser-control-note');
  if (el) { el.textContent = S.browser.note || BROWSER_CONTROL_HINT; el.className = 'meta' + (bad ? ' bad' : ''); }
}
function browserPairStatusText(text, bad) {
  var el = $('#browser-pair-status');
  if (!el) return;
  el.textContent = String(text || '');
  el.className = 'meta' + (bad ? ' bad' : '');
}
function browserPairStatus(text, bad) {
  S.browser.pairNote = text ? { text: String(text), bad: !!bad } : null;
  browserPairStatusText(text, bad);
}
function renderBrowserChrome() {
  var b = browserState();
  var pill = $('#browser-pill'), banner = $('#browser-banner');
  if (!pill || !banner) return;
  if (!b) { pill.hidden = true; banner.hidden = true; return; }
  var phase = browserPhase(b);
  pill.hidden = false;
  pill.textContent = 'browser: ' + (BROWSER_PHASES[phase] || phase.toLowerCase());
  pill.className = 'pill ' + (phase === 'RUNNING' ? 'ok' : (phase === 'ERROR' ? 'bad' : (phase === 'STARTING' || phase === 'PAUSED' ? 'warn' : 'mut')));
  var lines = [], bad = false;
  var stats = (b.stats && typeof b.stats === 'object') ? b.stats : {};
  var tabs = num(pick(stats, ['effective_tabs'])), target = num(pick(stats, ['target_tabs']));
  if (phase === 'ERROR') {
    bad = true;
    lines.push('Browser zber sa zastavil: ' + String(b.terminal_reason || 'bez uvedeného dôvodu'));
  } else if (browserActive(b)) {
    lines.push('Browser zber ' + (BROWSER_PHASES[phase] || phase));
  } else if (String((S.state || {}).mode || '').toUpperCase() === 'BROWSER') {
    lines.push('Režim BROWSER: zdroj je vybraný, zber nebeží' + (b.terminal_reason ? ' (' + String(b.terminal_reason) + ')' : ''));
  }
  if (browserActive(b)) {
    if (tabs !== null) lines.push('karty ' + fmtNum(tabs) + (target !== null ? '/' + fmtNum(target) : ''));
    var queue = num(pick(stats, ['queue_size'])), cycles = num(pick(stats, ['cycles'])), http = num(pick(stats, ['http_requests']));
    if (queue !== null) lines.push('fronta ' + fmtNum(queue));
    if (cycles !== null) lines.push('cykly ' + fmtNum(cycles));
    if (http !== null) lines.push('HTTP ' + fmtNum(http) + (num(pick(stats, ['http_errors'])) ? ' (chyby ' + fmtNum(pick(stats, ['http_errors'])) + ')' : ''));
    if (num(b.extension_seen_at) === null) lines.push('rozšírenie sa ešte neozvalo');
    if (S.poll.interval === 0) lines.push('automatická obnova je vypnutá – priebeh sa nebude aktualizovať');
  }
  if (!b.paired) lines.push('rozšírenie nie je spárované');
  if (!lines.length) { banner.hidden = true; return; }
  banner.hidden = false;
  banner.className = 'banner ' + (bad ? 'bad' : (phase === 'RUNNING' ? '' : 'warn'));
  banner.textContent = lines.join(' · ');
}
function renderBrowserStatus(b) {
  var pill = $('#browser-state-pill');
  var phase = b ? browserPhase(b) : null;
  if (pill) {
    pill.textContent = b ? (BROWSER_PHASES[phase] || phase) : 'server neposiela stav browser zberu';
    pill.className = 'pill ' + (!b ? 'mut' : (phase === 'RUNNING' ? 'ok' : (phase === 'ERROR' ? 'bad' : (phase === 'STARTING' || phase === 'PAUSED' ? 'warn' : 'mut'))));
  }
  setText('#browser-run', b && b.run_id ? String(b.run_id) : '–');
  setText('#browser-paired-id', b ? (b.paired ? ('spárované: ' + String(b.extension_id || '?')) : 'nespárované') : '–');
  setText('#browser-receiver-url', b && b.receiver_url ? String(b.receiver_url) : '–');
  if (b && b.receiver_url) setText('#browser-doc-url', String(b.receiver_url));
  setText('#browser-receiver-epoch', b && b.receiver_epoch ? String(b.receiver_epoch) : '–');
  agoCell('#browser-started', b && b.started_at);
  agoCell('#browser-extension-seen', b && b.extension_seen_at);
  agoCell('#browser-last-ingest', b && b.last_ingest_at);
  var feed = (b && b.feed && typeof b.feed === 'object') ? b.feed : null;
  var feedEl = $('#browser-feed-state');
  if (feedEl) {
    if (!feed) feedEl.textContent = '–';
    else {
      var bits = [String(feed.status || '?'), feed.usable ? 'použiteľné pre LiveSync' : 'diagnostické (nepoužiteľné)'];
      if (Array.isArray(feed.reasons) && feed.reasons.length) bits.push(feed.reasons.join('; '));
      feedEl.textContent = bits.join(' · ');
    }
  }
  var sockEl = $('#browser-feed-sockets');
  if (sockEl) {
    if (!feed) sockEl.textContent = '–';
    else {
      var sockets = feed.sockets && typeof feed.sockets === 'object' ? Object.keys(feed.sockets) : [];
      var connected = sockets.filter(function (sid) { return feed.sockets[sid] && feed.sockets[sid].state === 'connected'; });
      var sources = feed.sources && typeof feed.sources === 'object' ? Object.keys(feed.sources).length : 0;
      sockEl.textContent = 'WS sockety ' + connected.length + '/' + sockets.length + ' pripojené · zdroje (karty) ' + sources +
        ' · zápasy s trhmi ' + fmtNum(feed.fixtures_with_markets) + ' z ' + fmtNum(feed.fixtures_total) +
        ' · LIVE použiteľné ' + fmtNum(feed.fixtures_usable) + ' · ukončené ' + fmtNum(feed.fixtures_deleted);
    }
  }
  if (!S.browser.pairNote) {
    browserPairStatusText(b
      ? (b.paired
        ? ('Server hlási spárované rozšírenie ' + String(b.extension_id || '?') + '. Token sa už nezobrazuje – ak ho nemáš v popupe, spáruj znova.')
        : 'Nespárované. Vlož extension ID z rozšírenia a spáruj.')
      : 'Server neposiela stav browser zberu.', !b);
  }
  var termEl = $('#browser-terminal');
  if (termEl) {
    if (b && b.terminal_reason) { termEl.textContent = String(b.terminal_reason); termEl.className = 'v' + (browserPhase(b) === 'ERROR' ? ' termbad' : ''); }
    else { termEl.textContent = '– (beh nebol ukončený chybou)'; termEl.className = 'v'; }
  }
  setText('#browser-export-state', b
    ? (b.scanner_export_enabled ? 'zapnutý (výslovné povolenie používateľa)' : 'vypnutý – diagnostický režim')
    : '–');
  var toggle = $('#browser-export-toggle');
  if (toggle) {
    var on = !!(b && b.scanner_export_enabled);
    toggle.textContent = on ? 'Vypnúť scanner export…' : 'Zapnúť scanner export…';
    toggle.disabled = !b || (!on && !browserActive(b));
    toggle.title = !b ? 'Server neposiela stav browser zberu.' : (!on && !browserActive(b) ? 'Export sa dá zapnúť len počas aktívneho zberu.' : '');
  }
}
function renderBrowserControls(b) {
  var active = browserActive(b);
  var inputs = browserInputs(), adaptive = $('#browser-set-adaptive');
  Object.keys(inputs).forEach(function (key) { if (inputs[key]) inputs[key].disabled = active; });
  if (adaptive) adaptive.disabled = active;
  var confirm = $('#browser-start-confirm');
  if (confirm) confirm.disabled = active;
  var start = $('#browser-start'), stop = $('#browser-stop');
  if (start) {
    start.disabled = active || !browserConnected(b) || !(confirm && confirm.checked);
    start.title = !b ? 'Server neposiela stav browser zberu.' : (!browserConnected(b) ? 'Najprv spáruj rozšírenie.' : (active ? 'Zber už beží.' : ''));
  }
  if (stop) {
    stop.disabled = !active;
    stop.title = active ? '' : 'Zber nebeží.';
  }
  if (b && b.settings) syncBrowserInputs(b.settings);
  updateBrowserEstimate();
  browserNote(S.browser.note || BROWSER_CONTROL_HINT, S.browser.noteBad);
}
function renderBrowserStats(b) {
  var box = $('#browser-stats');
  if (!box) return;
  var stats = (b && b.stats && typeof b.stats === 'object') ? b.stats : {};
  var sig = JSON.stringify(stats) + '|' + browserPhase(b || {});
  if (sig === S.browser.sig) return;
  S.browser.sig = sig;
  if (!b || !Object.keys(stats).length) {
    box.innerHTML = '<p class="empty">Rozšírenie zatiaľ neposlalo žiadne štatistiky plánovača' + (browserActive(b) ? ' (zber sa rozbieha).' : '.') + '</p>';
    return;
  }
  var speed = num(pick(stats, ['requests_per_sec'])), latency = num(pick(stats, ['latency_ms']));
  var tiles = [
    ['Vlastné karty', fmtNum(pick(stats, ['effective_tabs'])), 'pracuje ' + fmtNum(pick(stats, ['active_tabs'])) + ' · cieľ ' + (num(pick(stats, ['target_tabs'])) === null ? '–' : fmtNum(pick(stats, ['target_tabs']))) + ' kariet'],
    ['Fronta cieľov', fmtNum(pick(stats, ['queue_size'])), 'naplánované navigácie'],
    ['Dokončené stránky', fmtNum(pick(stats, ['completed'])), 'dokončené návštevy hľadania'],
    ['Cykly', fmtNum(pick(stats, ['cycles'])), 'kolá hľadania zápasov'],
    ['Adaptívne zvýšenia / zníženia', fmtNum(pick(stats, ['ramp_count'])) + ' / ' + fmtNum(pick(stats, ['reduce_count'])), String(pick(stats, ['last_adaptive_reason']) || 'bez zmeny súbežnosti')],
    ['Timeouty / pomalé načítania', fmtNum(pick(stats, ['timeouts'])) + ' / ' + fmtNum(pick(stats, ['slow_loads'])), 'dôvody na zníženie súbežnosti'],
    ['Pripojené natívne sockety', fmtNum(pick(stats, ['sockets_connected'])), 'počet spojení nie je dôkazom úplnosti detailov'],
    ['Zber kurzov', fmtNum(pick(stats, ['collector_rate'])) + ' req/s', 'detaily ' + fmtNum(pick(stats, ['collector_fetches'])) + ' · chyby ' + fmtNum(pick(stats, ['collector_fetch_errors'])) + ' · rozpracované ' + fmtNum(pick(stats, ['collector_inflight']))],
    ['LIVE odbery', fmtNum(pick(stats, ['collector_subscriptions'])) + ' / ' + fmtNum(pick(stats, ['collector_desired'])), 'WS: ' + String(pick(stats, ['collector_ws']) || '–')],
    ['Brzdenie 429', fmtNum(pick(stats, ['throttles'])), pick(stats, ['throttle_paused_until']) ? 'pauza do ' + new Date(num(pick(stats, ['throttle_paused_until'])) * 1000).toLocaleTimeString('sk-SK') : 'bez pauzy'],
    ['HTTP požiadavky', fmtNum(pick(stats, ['http_requests'])), 'pozorované v kartách'],
    ['HTTP chyby', fmtNum(pick(stats, ['http_errors'])), 'neúspešné odpovede'],
    ['Latencia', latency === null ? '–' : fmtNum(latency) + ' ms', 'posledná pozorovaná odpoveď'],
    ['Tempo', speed === null ? '–' : fmtNum(speed) + '/s', 'pozorované, nie garantované'],
    ['Fáza plánovača', String(pick(stats, ['phase']) || '–'), String(pick(stats, ['terminal_reason']) || 'bez terminálneho dôvodu')]
  ];
  box.innerHTML = tiles.map(function (t) {
    return '<div class="tile"><div class="k">' + esc(t[0]) + '</div><div class="v">' + esc(t[1]) + '</div><div class="n">' + esc(t[2]) + '</div></div>';
  }).join('');
}
function renderBrowserTabs(b) {
  var box = $('#browser-tabs');
  var tabs = (b && Array.isArray(b.owned_tabs)) ? b.owned_tabs : [];
  setText('#browser-tabs-count', tabs.length ? '(' + tabs.length + ')' : '(žiadne)');
  if (!box) return;
  var sig = JSON.stringify(tabs);
  if (sig === S.browser.tabsSig) return;
  S.browser.tabsSig = sig;
  if (!tabs.length) {
    box.innerHTML = '<p class="empty">Rozšírenie nehlási vlastné karty' + (browserActive(b) ? ' (zber sa rozbieha).' : '.') + '</p>';
    return;
  }
  box.innerHTML = '<table><thead><tr><th>tab</th><th>typ</th><th>verejná cesta</th></tr></thead><tbody>' +
    tabs.slice(0, BROWSER_TAB_CAP).map(function (t) {
      return '<tr><td class="num">' + esc(t && t.tab_id !== undefined && t.tab_id !== null ? t.tab_id : '–') +
        '</td><td>' + esc((t && t.kind) || '–') +
        '</td><td class="mono">' + esc((t && t.path) || '–') + '</td></tr>';
    }).join('') + '</tbody></table>' +
    (tabs.length > BROWSER_TAB_CAP ? '<p class="meta">Zobrazených prvých ' + BROWSER_TAB_CAP + ' z ' + tabs.length + ' vlastných kariet.</p>' : '');
}
function browserRateRow(key, label, rates, fallbackScope) {
  var value = rates && rates[key] !== undefined ? rates[key] : null;
  if (value === null) return kv(label, null);
  var shown;
  if (value && typeof value === 'object') {
    var denominator = num(value.denominator), numerator = num(value.numerator), percent = num(value.percent);
    if (denominator === null) shown = 'neznámy menovateľ – nezávislý úplný katalóg nie je k dispozícii (spočítané ' + fmtNum(numerator) + ')';
    else if (denominator === 0) shown = 'menovateľ 0 – zatiaľ žiadne objavené záznamy';
    else shown = (percent === null ? 'percento sa neuvádza' : fmtPct(percent, 1)) + ' (' + fmtNum(numerator) + '/' + fmtNum(denominator) + ')';
  } else {
    shown = fmtFraction(value);
  }
  var scope = (value && typeof value === 'object' && typeof value.scope === 'string' && value.scope) ? value.scope : fallbackScope;
  return kv(label, shown + ' · ' + scope);
}
function renderBrowserCoverage(b) {
  var box = $('#browser-coverage'), ages = $('#browser-ages');
  if (!box || !ages) return;
  var m = (S.state && S.state.metrics && typeof S.state.metrics === 'object') ? S.state.metrics : null;
  var feed = (b && b.feed && typeof b.feed === 'object') ? b.feed : null;
  var sig = JSON.stringify([m ? [m.coverage, m.coverage_rates, m.ws, m.data_age_sec] : null, feed ? [feed.fixtures_with_markets, feed.fixtures_usable, feed.fixtures_total, feed.fixtures_deleted, feed.sockets] : null]);
  if (sig === S.browser.covSig) return;
  S.browser.covSig = sig;
  var rows = [];
  var cov = m && m.coverage && typeof m.coverage === 'object' ? m.coverage : null;
  var rates = m && m.coverage_rates && typeof m.coverage_rates === 'object' ? m.coverage_rates : null;
  var discovery = cov && cov.discovery ? cov.discovery : null;
  rows.push(kv('Objavené zápasy (discovery)', discovery
    ? (fmtNum(discovery.fixtures) + ' zápasov · ' + fmtNum(discovery.sports) + ' športov (' + fmtNum(discovery.sports_live) + ' LIVE) · ' + fmtNum(discovery.categories) + ' kategórií · ' + fmtNum(discovery.tournaments) + ' turnajov')
    : null));
  rows.push(kv('Rozdelenie objavenia', discovery
    ? ('zo štruktúry ' + fmtNum(discovery.fixtures_from_structure) + ' · len z detailov ' + fmtNum(discovery.fixtures_from_details_only) + ' · športy bez záznamu ' + fmtNum(discovery.sports_without_recorded_fixtures))
    : null));
  rows.push(browserRateRow('discovery_coverage', 'Pokrytie objavenia', rates, 'objavené záznamy, nie celá ponuka'));
  rows.push(browserRateRow('overview_coverage', 'Pokrytie prehľadu (overview)', rates, 'iba objavené záznamy, nie celá aktuálna ponuka'));
  rows.push(browserRateRow('full_detail_coverage', 'Pokrytie úplného detailu', rates, 'iba objavené záznamy, nie celá aktuálna ponuka'));
  rows.push(browserRateRow('fresh_detail_coverage', 'Pokrytie čerstvého detailu', rates, 'iba objavené záznamy, nie celá aktuálna ponuka'));
  if (cov && cov.full) rows.push(kv('Úplný detail (počty)', fmtNum(cov.full.fixtures) + ' zápasov · ' + fmtNum(cov.full.markets) + ' trhov · ' + fmtNum(cov.full.outcomes) + ' výsledkov'));
  if (cov && cov.overview) rows.push(kv('Prehľad (počty)', fmtNum(cov.overview.fixtures) + ' zápasov · ' + fmtNum(cov.overview.markets) + ' trhov · ' + fmtNum(cov.overview.outcomes) + ' výsledkov'));
  if (cov && cov.fresh) rows.push(kv('Časová stopa', 'známy čas ' + fmtNum(cov.fresh.known_timestamp) + ' · neznámy čas ' + fmtNum(cov.fresh.unknown_timestamp) + ' · stale ' + fmtNum(cov.fresh.stale)));
  var ws = m && m.ws && typeof m.ws === 'object' ? m.ws : null;
  rows.push(kv('Aktívny detailový WS odber', ws ? (fmtNum(pick(ws, ['tracked'])) + ' zápasov · stav ' + String(pick(ws, ['state', 'status']) || '?')) : null));
  rows.push(kv('WS sockety (feed)', feed
    ? (Object.keys(feed.sockets || {}).length + ' socketov · zápasy s trhmi ' + fmtNum(feed.fixtures_with_markets) + ' z ' + fmtNum(feed.fixtures_total) + ' · použiteľné LIVE ' + fmtNum(feed.fixtures_usable) + ' · ukončené ' + fmtNum(feed.fixtures_deleted))
    : null));
  box.innerHTML = rows.join('');
  var age = m && m.data_age_sec ? m.data_age_sec : null;
  ages.innerHTML = [
    kv('Vek dát p50', age && age.p50 !== undefined ? fmtSec(age.p50) : null),
    kv('Vek dát p95', age && age.p95 !== undefined ? fmtSec(age.p95) : null),
    kv('Vek dát p99', age && age.p99 !== undefined ? fmtSec(age.p99) : null),
    kv('Feed potvrdený (posledný rám)', feed && num(feed.confirmed_at) ? agoText(feed.confirmed_at) : null),
    kv('Stale hranica feedu', feed && num(feed.stale_after) ? fmtSec(feed.stale_after) : null)
  ].join('');
  var note = $('#browser-coverage-note');
  if (note) {
    note.textContent = !m
      ? 'Metriky zdroja nie sú k dispozícii – pokrytie sa nedá vykázať.'
      : 'Percentá platia iba pre objavené záznamy; celá ponuka nemá nezávislý menovateľ. LIVE vyžaduje potvrdenú kontinuitu, PRE-MATCH čerstvý detail pred začiatkom zápasu.' +
        (b && b.paired ? '' : ' Rozšírenie nie je spárované, takže pokrytie je statické.');
  }
}
function browserIssueClass(kind) {
  var k = String(kind || '').toUpperCase();
  if (/ERROR|DENIED|BLOCK|FORBID|OVERFLOW|GAP|INVALID|DROPPED|MISSING|CLOSED|CHALLENGE/.test(k)) return 'bad';
  if (/STALE|TIMEOUT|SLOW|SUSPEND|PAUSE|RATE|RETRY|UNKNOWN/.test(k)) return 'warn';
  return 'mut';
}
function browserIssueNode(issue) {
  var wrap = document.createElement('div');
  wrap.className = 'issue';
  var head = document.createElement('div');
  head.className = 'hd';
  var kind = String(pick(issue, ['kind', 'type']) || '?');
  var kindEl = document.createElement('span');
  kindEl.className = 'pill ' + browserIssueClass(kind);
  kindEl.textContent = kind;
  head.appendChild(kindEl);
  var code = pick(issue, ['code', 'status']);
  if (code !== undefined && code !== null && code !== '') {
    var codeEl = document.createElement('span');
    codeEl.className = 'chip';
    codeEl.textContent = 'kód ' + String(code);
    head.appendChild(codeEl);
  }
  var at = num(issue && issue.at);
  if (at) {
    var atEl = document.createElement('span');
    atEl.className = 'meta';
    atEl.setAttribute('data-ts', String(at));
    atEl.setAttribute('data-ts-prefix', '');
    atEl.setAttribute('title', fmtTs(at));
    atEl.textContent = ago(at);
    head.appendChild(atEl);
  }
  var message = pick(issue, ['message', 'reason']);
  if (message !== undefined && message !== null && message !== '') {
    var msgEl = document.createElement('b');
    msgEl.textContent = String(message);
    head.appendChild(msgEl);
  }
  ['source_key', 'fixture_id', 'market_id', 'outcome_id'].forEach(function (key) {
    var value = issue ? issue[key] : null;
    if (value === undefined || value === null || value === '') return;
    var chip = document.createElement('span');
    chip.className = 'chip';
    chip.textContent = key + ' ' + String(value);
    head.appendChild(chip);
  });
  var link = safeUrl(issue && (issue.link || issue.url));
  if (link) {
    var anchor = document.createElement('a');
    anchor.href = link;
    anchor.target = '_blank';
    anchor.rel = 'noopener';
    anchor.textContent = 'Fortuna ↗';
    head.appendChild(anchor);
  }
  wrap.appendChild(head);
  var raw = issue ? issue.raw : null;
  if (raw !== undefined && raw !== null) {
    var details = document.createElement('details');
    var summary = document.createElement('summary');
    summary.className = 'meta';
    summary.textContent = 'raw dôkaz (bezpečný text, nie HTML)';
    details.appendChild(summary);
    var pre = document.createElement('pre');
    pre.className = 'ira';
    var text;
    try { text = typeof raw === 'string' ? raw : JSON.stringify(raw, null, 2); } catch (e) { text = String(raw); }
    pre.textContent = text.length > 20000 ? text.slice(0, 20000) + '\n… (skrátené)' : text;
    details.appendChild(pre);
    wrap.appendChild(details);
  }
  return wrap;
}
function renderBrowserIssues(b) {
  var box = $('#browser-issues'), empty = $('#browser-issues-empty');
  var issues = (b && Array.isArray(b.issues)) ? b.issues : [];
  setText('#browser-issues-count', issues.length ? '(' + issues.length + ')' : '(žiadne)');
  if (!box) return;
  var sig = String(issues.length) + '|' + issues.slice(0, BROWSER_ISSUE_CAP).map(function (i) { return String(pick(i, ['at'])) + String(pick(i, ['kind'])) + String(pick(i, ['code'])) + String(pick(i, ['message'])); }).join('~');
  if (sig === S.browser.issuesSig) { if (empty) empty.hidden = issues.length > 0; return; }
  S.browser.issuesSig = sig;
  while (box.firstChild) box.removeChild(box.firstChild);
  if (!issues.length) {
    if (empty) empty.hidden = false;
    return;
  }
  if (empty) empty.hidden = true;
  var fragment = document.createDocumentFragment();
  issues.slice(0, BROWSER_ISSUE_CAP).forEach(function (issue) { fragment.appendChild(browserIssueNode(issue)); });
  if (issues.length > BROWSER_ISSUE_CAP) {
    var more = document.createElement('p');
    more.className = 'meta';
    more.textContent = 'Zobrazených prvých ' + BROWSER_ISSUE_CAP + ' z ' + issues.length + ' chýb; staršie záznamy sa vo feede orezávajú.';
    fragment.appendChild(more);
  }
  box.appendChild(fragment);
}
function renderBrowser() {
  var b = browserState();
  renderBrowserChrome();
  renderBrowserStatus(b);
  renderBrowserControls(b);
  renderBrowserStats(b);
  renderBrowserTabs(b);
  renderBrowserCoverage(b);
  renderBrowserIssues(b);
}
function applyBrowserResponse(res) {
  var value = (res && typeof res === 'object' && typeof res.state === 'string' && ('paired' in res || 'owned_tabs' in res)) ? res : null;
  if (value) {
    if (S.state) S.state.browser = value;
    S.browser.sig = ''; S.browser.tabsSig = ''; S.browser.covSig = ''; S.browser.issuesSig = '';
    renderBrowser();
    renderBrowserChrome();
  }
}
async function pairBrowserExtension() {
  var input = $('#browser-pair-id');
  var id = String(input ? input.value : '').trim().toLowerCase();
  if (!/^[a-p]{32}$/.test(id)) {
    browserPairStatus('Extension ID musí byť presne 32 písmen a–p (skopíruj ID z chrome://extensions).', true);
    toast('Extension ID nemá 32 písmen a–p.', 'bad');
    return;
  }
  browserPairStatus('Párujem…');
  try {
    var res = await api('/api/browser/pair', { method: 'POST', body: { extension_id: id } });
    BROWSER_TOKEN.value = String((res && res.token) || '');
    BROWSER_TOKEN.extension_id = String((res && res.extension_id) || id);
    var field = $('#browser-pair-token'), box = $('#browser-pair-once');
    if (field) field.value = BROWSER_TOKEN.value;
    if (box) box.hidden = !BROWSER_TOKEN.value;
    browserPairStatus('Spárované: ' + BROWSER_TOKEN.extension_id + ' · receiver ' + String((res && res.receiver_url) || '?') + ' · epoch ' + String((res && res.receiver_epoch) || '?') + '.');
    if (input) input.value = BROWSER_TOKEN.extension_id;
    if (BROWSER_TOKEN.value) toast('Spárované – token je zobrazený raz nižšie.', 'ok');
    else toast('Server nevrátil token; spáruj znova.', 'bad');
    S.browser.note = 'Rozšírenie spárované. Vlož token do popupu rozšírenia a over „rozšírenie sa ozvalo“.';
    S.browser.noteBad = false;
    pollState(true);
  } catch (e) {
    browserPairStatus('Párovanie zlyhalo: ' + e.message, true);
    toast('Párovanie zlyhalo: ' + e.message, 'bad');
  }
}
function copyBrowserToken() {
  var field = $('#browser-pair-token');
  var value = BROWSER_TOKEN.value || (field ? field.value : '');
  if (!value) { toast('Token už nie je k dispozícii – spáruj rozšírenie znova.', 'bad'); return; }
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(value).then(function () { toast('Token skopírovaný do schránky.', 'ok'); }, function () { toast('Kopírovanie nedostupné – označ token a skopíruj ručne.', 'bad'); });
  } else toast('Kopírovanie nedostupné – označ token a skopíruj ručne.', 'bad');
}
function hideBrowserToken() {
  BROWSER_TOKEN.value = '';
  var field = $('#browser-pair-token'), box = $('#browser-pair-once');
  if (field) field.value = '';
  if (box) box.hidden = true;
  browserPairStatus('Token skrytý z tejto stránky. Ak nie je uložený v rozšírení, spáruj znova (nový token).');
}
async function startBrowserCollection() {
  var b = browserState();
  var settings = browserSettingsFromInputs();
  if (browserActive(b)) { toast('Browser zber už beží.', 'bad'); return; }
  var confirm = $('#browser-start-confirm');
  if (!confirm || !confirm.checked) { browserNote('Najprv zaškrtni potvrdenie o rozsahu zberu.', true); toast('Browser zber: potvrď rozsah zberu.', 'bad'); return; }
  var lines = [
    'Rozšírenie: ' + (browserConnected(b) ? String(b.extension_id) : 'nepárované – server štart odmietne'),
    'Karty: ' + (settings.adaptive ? settings.initial_tabs + ' → max ' + settings.max_tabs + ' (adaptívne)' : settings.initial_tabs + ' (bez adaptácie, max ' + settings.max_tabs + ')'),
    'HTTP stop-prah: ' + (settings.http_stop_threshold ? settings.http_stop_threshold + ' pozorovaných požiadaviek' : 'vypnutý'),
    'Tempo hľadania: min. odstup navigácií ' + fmtSec(settings.min_navigation_sec) + ' · timeout stránky ' + fmtDuration(settings.detail_timeout_sec),
    'Pauza pred ďalším kolom hľadania: ' + fmtDuration(settings.cycle_sec),
    'Kurzy: zberová karta odoberá všetky LIVE zápasy a sťahuje PREMATCH detaily; tempo sa prispôsobuje samo, 429 ho zníži.',
    'Dáta tohto zberu sú v pamäti behu: nový Start alebo reštart aplikácie resetuje katalóg aj snímky – pred novým štartom ich vyexportuj (Validation Results → Export JSON/CSV). História validačných behov sa nemení.',
    'Toto je jednorazový príkaz: po reštarte Chrome ani service workeru sa zber sám neobnoví.'
  ];
  var ok = await confirmDialog({
    title: 'Spustenie browser zberu',
    text: 'Zber otvorí vlastné karty Chrome: navigačné hľadajú zápasy, zberová karta sama sťahuje kurzy. Skontroluj nastavenia:',
    lines: lines,
    checkbox: 'Rozumiem, že zber otvorí vlastné karty Chrome, sám odoberá LIVE kurzy a sťahuje detaily zápasov Fortuny (pri 429 iba spomalí) a že pri odmietnutí (403/výzva) sa beh nevratne zastaví.',
    button: 'Spustiť browser zber'
  });
  if (!ok) return;
  browserNote('Odosielam príkaz na spustenie…');
  try {
    var res = await api('/api/browser/start', { method: 'POST', body: { confirmed: true, settings: settings } });
    S.browser.dirty.clear();
    applyBrowserResponse(res);
    browserNote('Príkaz odoslaný. Rozšírenie sa prihlási do ~2 s; karty sa otvoria len v Chrome, panel zostáva lokálny.');
    toast('Browser zber spustený' + (res && res.run_id ? ' (beh ' + res.run_id + ')' : '') + ' – čakám na rozšírenie.', 'ok');
    pollState(true);
  } catch (e) {
    browserNote('Spustenie zlyhalo: ' + e.message, true);
    toast('Browser zber sa nespustil: ' + e.message, 'bad');
  }
}
async function stopBrowserCollection() {
  var b = browserState();
  if (!browserActive(b)) { toast('Browser zber nebeží.', 'bad'); return; }
  var ok = await confirmDialog({
    title: 'Zastavenie browser zberu',
    text: 'Stop zruší frontu aj všetky budúce navigácie.',
    lines: [
      'Zavrú sa iba karty vytvorené rozšírením; cudzie karty zostanú nedotknuté.',
      'Po Stop sa zber sám neobnoví – ani po reštarte Chrome či service workeru.',
      'Už rozbehnuté požiadavky natívnej stránky sa môžu ešte dokončiť a vykážu sa ako dobeh.'
    ],
    checkbox: 'Rozumiem, že Stop je konečný a ďalší zber vyžaduje nový výslovný štart.',
    button: 'Zastaviť zber'
  });
  if (!ok) return;
  browserNote('Zastavujem zber…');
  try {
    var res = await api('/api/browser/stop', { method: 'POST' });
    applyBrowserResponse(res);
    browserNote('Zber zastavený; zdroj BROWSER zostáva vybraný až do reštartu aplikácie.');
    toast('Browser zber zastavený.', 'ok');
    pollState(true);
  } catch (e) {
    browserNote('Zastavenie zlyhalo: ' + e.message, true);
    toast('Zastavenie zlyhalo: ' + e.message, 'bad');
  }
}
async function toggleScannerExport() {
  var b = browserState();
  if (!b) { toast('Server neposiela stav browser zberu.', 'bad'); return; }
  var enable = !b.scanner_export_enabled;
  var ok = await confirmDialog({
    title: enable ? 'Zapnutie scanner exportu' : 'Vypnutie scanner exportu',
    text: enable ? 'Export sprístupní /odds/v1 zberného procesu pre scanner (INGEST_REMOTE).' : 'Export pre scanner sa vypne.',
    lines: enable
      ? ['Zapnutie nič nespúšťa v produkcii ani v Telegrame.', 'Bez aktívneho zberu server export odmietne.', 'Raw a stale dáta zostávajú viditeľné v paneli; použiteľnosť stavov sa nemení automaticky.']
      : ['Panel aj feed zostávajú nezmenené; /odds/v1 vráti nepoužiteľný zdroj (diagnostic_only).'],
    checkbox: 'Rozumiem, že ide o lokálne povolenie čítania, nie o spustenie scannera.',
    button: enable ? 'Zapnúť export' : 'Vypnúť export'
  });
  if (!ok) return;
  try {
    var res = await api('/api/browser/scanner-export', { method: 'POST', body: { confirmed: true, enabled: enable } });
    applyBrowserResponse(res);
    browserNote(enable ? 'Scanner export zapnutý.' : 'Scanner export vypnutý.');
    toast(enable ? 'Scanner export zapnutý.' : 'Scanner export vypnutý.', 'ok');
    pollState(true);
  } catch (e) {
    browserNote('Scanner export: ' + e.message, true);
    toast('Scanner export zlyhal: ' + e.message, 'bad');
  }
}

/* ------------------------------------------------------- 23. pomocníci pre akcie */
function debounce(fn, ms) {
  var t = null;
  return function () {
    var args = arguments, self = this;
    clearTimeout(t);
    t = setTimeout(function () { t = null; fn.apply(self, args); }, ms);
  };
}
function copyText(text) {
  var value = String(text === null || text === undefined ? '' : text);
  function fallback() { toast('Kopírovanie nedostupné – skopíruj ručne: ' + value); }
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(value).then(function () { toast('Skopírované: ' + value, 'ok'); }, fallback);
  } else fallback();
}
function showResultsFor(runId) {
  if (runId) {
    var target = String(runId);
    var sel = $('#results-run');
    var matched = false;
    if (sel) Array.prototype.forEach.call(sel.options, function (opt) { if (opt.value === target) { sel.value = target; matched = true; } });
    S.results.run_id = target;
    if (!matched && sel) { var opt = document.createElement('option'); opt.value = target; opt.textContent = target; sel.appendChild(opt); sel.value = target; }
  }
  setView('vysledky');
  loadResults(true);
}
function showMetricsFor(runId) {
  if (runId && S.runsCompare.ids.indexOf(String(runId)) < 0) {
    S.runsCompare.ids = S.runsCompare.ids.concat([String(runId)]).slice(-8);
    renderRunsCompareSelect();
  }
  setView('metriky');
  if (S.runsCompare.ids.length >= 2) compareRuns();
}
function openFixture(fid) {
  if (!fid) return;
  if (String(S.selected) !== String(fid)) selectFixture(fid);
  setView('zapasy');
}

/* ------------------------------------------------------- 24. udalosti */
function bindEvents() {
  var nav = $('#nav');
  if (nav) nav.addEventListener('click', function (e) {
    var btn = e.target.closest ? e.target.closest('button[data-view]') : null;
    if (btn) setView(btn.getAttribute('data-view'));
  });
  window.addEventListener('hashchange', function () { setView(String(location.hash || '').replace('#', ''), true); });
  var poll = $('#poll-interval');
  if (poll) poll.addEventListener('change', function () { applyPollInterval(clampInt(poll.value, 0, 60000, 2000)); });

  var search = $('#match-search');
  if (search) search.addEventListener('input', debounce(function () { S.filter.q = search.value; S.filterShown = MATCH_PAGE; S.matchesDirty = true; if (S.view === 'zapasy') renderMatches(); }, 150));
  ['#filter-mode', '#filter-sport', '#filter-category', '#filter-tournament', '#filter-completeness', '#filter-sort'].forEach(function (sel) {
    var el = $(sel);
    if (!el) return;
    el.addEventListener('change', function () {
      var key = sel.replace('#filter-', '');
      var map = { mode: 'mode', sport: 'sport', category: 'category', tournament: 'tournament', completeness: 'completeness', sort: 'sort' };
      S.filter[map[key] || key] = el.value;
      S.filterShown = MATCH_PAGE;
      renderMatches();
      renderCatalog();
    });
  });
  var reset = $('#filter-reset');
  if (reset) reset.addEventListener('click', function () {
    S.filter = { q: '', mode: '', sport: '', category: '', tournament: '', completeness: '', sort: 'updated' };
    S.filterShown = MATCH_PAGE;
    ['#match-search'].forEach(function (s) { var el = $(s); if (el) el.value = ''; });
    $('#filter-mode').value = ''; $('#filter-sport').value = ''; $('#filter-category').value = ''; $('#filter-tournament').value = ''; $('#filter-completeness').value = ''; $('#filter-sort').value = 'updated';
    renderMatches();
    renderCatalog();
  });

  document.addEventListener('click', function (e) {
    var t = e.target;
    if (t.closest && t.closest('#match-more-btn')) {
      S.filterShown += MATCH_PAGE;
      renderMatches();
      return;
    }
    var pick = t.closest ? t.closest('#match-list .pick') : null;
    if (pick) { selectFixture(pick.getAttribute('data-fid')); return; }
    var catalogBtn = t.closest ? t.closest('#catalog-tree button.node-btn') : null;
    if (catalogBtn) {
      var kind = catalogBtn.getAttribute('data-kind');
      var id = catalogBtn.getAttribute('data-id');
      if (kind === 'sport') { S.filter.sport = (S.filter.sport === id ? '' : id); }
      else if (kind === 'category') { S.filter.category = (S.filter.category === id ? '' : id); }
      else if (kind === 'tournament') { S.filter.tournament = (S.filter.tournament === id ? '' : id); }
      S.filterShown = MATCH_PAGE;
      renderFilterOptions();
      var fsel = { sport: '#filter-sport', category: '#filter-category', tournament: '#filter-tournament' }[kind];
      if (fsel && $(fsel)) $(fsel).value = (kind === 'sport' ? S.filter.sport : (kind === 'category' ? S.filter.category : S.filter.tournament));
      renderMatches();
      renderCatalog();
      return;
    }
    var summary = t.closest ? t.closest('#catalog-tree summary') : null;
    if (summary) {
      var det = summary.parentElement;
      setTimeout(function () {
        var key = det && det.getAttribute ? det.getAttribute('data-ckey') : null;
        if (!key) return;
        if (det.open) S.catalogOpen.add(key); else S.catalogOpen.delete(key);
      }, 0);
      return;
    }
    var act = t.closest ? t.closest('[data-act]') : null;
    if (!act) return;
    var action = act.getAttribute('data-act');
    if (action === 'toggle') {
      var mid = act.getAttribute('data-mid');
      if (S.expanded.has(mid)) S.expanded.delete(mid); else S.expanded.add(mid);
      renderMarkets();
    } else if (action === 'raw-jump') {
      jumpRawToMarket(act.getAttribute('data-mid'));
    } else if (action === 'run') {
      startRun(act.getAttribute('data-test'));
    } else if (action === 'add-fixture') {
      var card = act.closest('.test-card');
      if (!card) return;
      if (!S.selected) { toast('Najprv vyber zápas v Zápasoch.', 'bad'); return; }
      var id = card.getAttribute('data-test');
      var cfg = cfgFor(id);
      var ids = parseIds(cfg.fixture_ids);
      if (ids.indexOf(String(S.selected)) < 0) ids.push(String(S.selected));
      cfg.fixture_ids = ids.join(', ');
      var ta = $('.test-fixture-ids', card);
      if (ta) ta.value = cfg.fixture_ids;
      syncCardFromInputs(card);
      toast('Zápas ' + S.selected + ' pridaný do vzorky testu ' + id, 'ok');
    } else if (action === 'stop-run') {
      stopRun(act.getAttribute('data-run'));
    } else if (action === 'show-results') {
      showResultsFor(act.getAttribute('data-run'));
    } else if (action === 'show-metrics') {
      showMetricsFor(act.getAttribute('data-run'));
    } else if (action === 'open-fixture') {
      openFixture(act.getAttribute('data-fid'));
    } else if (action === 'compare-fixture') {
      var fid = act.getAttribute('data-fid');
      if (!fid) { toast('Záznam nemá fixture_id – porovnať sa nedá.', 'bad'); return; }
      openFixture(fid);
      loadCompare();
      var panel = $('#compare-panel');
      if (panel) { panel.scrollIntoView({ block: 'start' }); }
    }
  });

  var cards = $('#test-cards');
  if (cards) {
    var sync = function (e) {
      var card = e.target && e.target.closest ? e.target.closest('.test-card') : null;
      if (card) syncCardFromInputs(card);
    };
    cards.addEventListener('input', sync);
    cards.addEventListener('change', sync);
  }

  var detailRefresh = $('#detail-refresh');
  if (detailRefresh) detailRefresh.addEventListener('click', function () {
    if (!S.selected) return;
    S.bundleSig = '';
    S.markets.offset = 0;
    loadBundle(S.selected);
    toast('Obnovujem detail ' + S.selected + '…');
  });
  var detailCompare = $('#detail-compare');
  if (detailCompare) detailCompare.addEventListener('click', loadCompare);
  var copyId = $('#detail-copy-id');
  if (copyId) copyId.addEventListener('click', function () { copyText(S.selected || ''); });
  var verify = $('#detail-verify');
  if (verify) verify.addEventListener('click', verifySelectedFixture);

  var marketSearch = $('#market-search');
  if (marketSearch) marketSearch.addEventListener('input', debounce(function () {
    S.markets.q = marketSearch.value;
    S.markets.offset = 0;
    loadMarketsPage();
  }, 250));
  ['#market-status', '#market-normalized'].forEach(function (sel) {
    var el = $(sel);
    if (!el) return;
    el.addEventListener('change', function () {
      if (sel === '#market-status') S.markets.status = el.value;
      else S.markets.normalized = el.value;
      S.markets.offset = 0;
      loadMarketsPage();
    });
  });
  var pageSize = $('#market-page-size');
  if (pageSize) pageSize.addEventListener('change', function () {
    S.markets.limit = clampInt(pageSize.value, 1, 200, 80);
    S.markets.offset = 0;
    savePrefs();
    loadMarketsPage();
  });
  var group = $('#market-group');
  if (group) group.addEventListener('change', function () { S.markets.group = group.value; renderMarkets(); });
  function goPage(delta) {
    var p = S.markets;
    var pages = Math.max(1, Math.ceil((p.total || 0) / p.limit));
    var page = Math.floor(p.offset / p.limit) + delta;
    if (page < 0) page = 0;
    if (page > pages - 1) page = pages - 1;
    p.offset = page * p.limit;
    loadMarketsPage();
  }
  [['#market-first', -1e9], ['#market-prev', -1], ['#market-prev2', -1], ['#market-next', 1], ['#market-next2', 1], ['#market-last', 1e9]].forEach(function (pair) {
    var el = $(pair[0]);
    if (!el) return;
    el.addEventListener('click', function () {
      if (pair[1] === -1e9) { S.markets.offset = 0; loadMarketsPage(); return; }
      if (pair[1] === 1e9) {
        var pages = Math.max(1, Math.ceil((S.markets.total || 0) / S.markets.limit));
        S.markets.offset = (pages - 1) * S.markets.limit;
        loadMarketsPage();
        return;
      }
      goPage(pair[1]);
    });
  });
  var go = $('#market-page-go');
  if (go) go.addEventListener('click', function () {
    var jump = $('#market-page-jump');
    var pages = Math.max(1, Math.ceil((S.markets.total || 0) / S.markets.limit));
    var page = clampInt(jump ? jump.value : 1, 1, pages, 1) - 1;
    S.markets.offset = page * S.markets.limit;
    loadMarketsPage();
  });

  var rawSource = $('#raw-source');
  if (rawSource) rawSource.addEventListener('change', function () {
    rawSetSource(rawSource.value, true);
    var q = $('#raw-search').value;
    if (q) rawSearch(q);
  });
  var rawSearchInput = $('#raw-search');
  if (rawSearchInput) rawSearchInput.addEventListener('input', debounce(function () { rawSearch(rawSearchInput.value); }, 200));
  var rawPrev = $('#raw-prev');
  if (rawPrev) rawPrev.addEventListener('click', function () { gotoRawHit(-1); });
  var rawNext = $('#raw-next');
  if (rawNext) rawNext.addEventListener('click', function () { gotoRawHit(1); });
  var viewer = $('#raw-viewer');
  if (viewer) {
    var raf = 0;
    viewer.addEventListener('scroll', function () {
      if (raf) return;
      raf = requestAnimationFrame(function () { raf = 0; paintRaw(); });
    });
    viewer.addEventListener('keydown', function (e) {
      var keys = ['ArrowDown', 'ArrowUp', 'PageDown', 'PageUp', 'Home', 'End'];
      if (keys.indexOf(e.key) < 0) return;
      e.preventDefault();
      var step = (e.key === 'PageDown' ? viewer.clientHeight : (e.key === 'PageUp' ? -viewer.clientHeight : (e.key === 'ArrowDown' ? RAW_LINE_H * 3 : (e.key === 'ArrowUp' ? -RAW_LINE_H * 3 : 0))));
      if (e.key === 'Home') viewer.scrollTop = 0;
      else if (e.key === 'End') viewer.scrollTop = viewer.scrollHeight;
      else viewer.scrollTop = viewer.scrollTop + step;
      paintRaw();
    });
  }

  var cPrev = $('#compare-prev');
  if (cPrev) cPrev.addEventListener('click', function () { S.compare.page = Math.max(0, S.compare.page - 1); renderCompareTable(); });
  var cNext = $('#compare-next');
  if (cNext) cNext.addEventListener('click', function () { S.compare.page = S.compare.page + 1; renderCompareTable(); });
  var cSize = $('#compare-page-size');
  if (cSize) cSize.addEventListener('change', function () { S.compare.pageSize = clampInt(cSize.value, 5, 200, 50); S.compare.page = 0; savePrefs(); renderCompareTable(); });

  var refFile = $('#reference-file');
  if (refFile) refFile.addEventListener('change', function () {
    var file = refFile.files && refFile.files[0];
    if (!file) return;
    var reader = new FileReader();
    reader.onload = function () {
      S.refText = String(reader.result || '');
      var ta = $('#reference-payload');
      if (ta) ta.value = S.refText.length > 200000 ? S.refText.slice(0, 200000) + '\n… (náhľad skrátený, odošle sa celý súbor ' + file.name + ')' : S.refText;
      $('#reference-result').textContent = 'súbor načítaný: ' + file.name + ' (' + fmtBytes(file.size) + ')'; 
      if (S.refText.length > 200000) toast('Veľký súbor: v poli je len náhľad, odošle sa celý obsah súboru.', null);
    };
    reader.onerror = function () { toast('Súbor sa nepodarilo prečítať.', 'bad'); };
    reader.readAsText(file);
  });
  var refPayload = $('#reference-payload');
  if (refPayload) refPayload.addEventListener('input', function () { S.refText = ''; });
  var refNow = $('#reference-now');
  if (refNow) refNow.addEventListener('click', function () {
    var el = $('#reference-captured-at');
    if (el) el.value = String(Math.round(Date.now() / 1000));
    toast('Čas zachytenia vyplnený na teraz – je to tvrdenie o dôkaze, nie odhad servera.');
  });
  var refSubmit = $('#reference-submit');
  if (refSubmit) refSubmit.addEventListener('click', submitReference);

  var resultsRun = $('#results-run');
  if (resultsRun) resultsRun.addEventListener('change', function () { S.results.run_id = resultsRun.value; loadResults(true); });
  var errorsOnly = $('#results-errors-only');
  if (errorsOnly) errorsOnly.addEventListener('change', function () { S.results.errors_only = errorsOnly.checked; loadResults(true); });
  ['#results-severity', '#results-type'].forEach(function (sel) {
    var el = $(sel);
    if (!el) return;
    el.addEventListener('change', function () {
      if (sel === '#results-severity') S.results.severity = el.value; else S.results.type = el.value;
      S.results.page = 0;
      renderResults();
    });
  });
  var rSearch = $('#results-search');
  if (rSearch) rSearch.addEventListener('input', debounce(function () { S.results.q = rSearch.value; S.results.page = 0; renderResults(); }, 200));
  var rRefresh = $('#results-refresh');
  if (rRefresh) rRefresh.addEventListener('click', function () { loadResults(true); });
  var rPrev = $('#results-prev');
  if (rPrev) rPrev.addEventListener('click', function () { S.results.page = Math.max(0, S.results.page - 1); renderResults(); });
  var rNext = $('#results-next');
  if (rNext) rNext.addEventListener('click', function () { S.results.page = S.results.page + 1; renderResults(); });
  var eJson = $('#export-json');
  if (eJson) eJson.addEventListener('click', function () { exportResults('json'); });
  var eCsv = $('#export-csv');
  if (eCsv) eCsv.addEventListener('click', function () { exportResults('csv'); });

  var compareBox = $('#runs-compare-select');
  if (compareBox) compareBox.addEventListener('change', function (e) {
    var input = e.target && e.target.getAttribute ? e.target : null;
    if (!input || input.getAttribute('data-run') === null) return;
    var id = String(input.getAttribute('data-run'));
    var ids = S.runsCompare.ids.filter(function (x) { return x !== id; });
    if (input.checked) ids.push(id);
    S.runsCompare.ids = ids.slice(-8);
    renderRunsCompareSelect();
  });
  var cButton = $('#runs-compare-button');
  if (cButton) cButton.addEventListener('click', compareRuns);

  var pairForm = $('#browser-pair-form');
  if (pairForm) pairForm.addEventListener('submit', function (e) { e.preventDefault(); pairBrowserExtension(); });
  var pairCopy = $('#browser-pair-copy');
  if (pairCopy) pairCopy.addEventListener('click', copyBrowserToken);
  var pairHide = $('#browser-pair-hide');
  if (pairHide) pairHide.addEventListener('click', hideBrowserToken);
  var exportToggle = $('#browser-export-toggle');
  if (exportToggle) exportToggle.addEventListener('click', toggleScannerExport);
  var browserStart = $('#browser-start');
  if (browserStart) browserStart.addEventListener('click', startBrowserCollection);
  var browserStop = $('#browser-stop');
  if (browserStop) browserStop.addEventListener('click', stopBrowserCollection);
  var browserConfirm = $('#browser-start-confirm');
  if (browserConfirm) browserConfirm.addEventListener('change', function () { renderBrowserControls(browserState()); });
  var browserControl = $('#browser-control');
  if (browserControl) {
    browserControl.addEventListener('input', function (e) {
      var key = browserKeyOfInput(e.target);
      if (!key) return;
      S.browser.dirty.add(key);
      updateBrowserEstimate();
    });
    browserControl.addEventListener('change', function (e) {
      var key = browserKeyOfInput(e.target);
      if (!key) return;
      if (key !== 'adaptive') e.target.value = String(clampNumber(e.target.value, BROWSER_LIMITS[key], BROWSER_LIMITS[key].fallback));
      updateBrowserEstimate();
    });
  }

  document.addEventListener('keydown', function (e) {
    if (e.key === '/' && !/(INPUT|TEXTAREA|SELECT)/.test((e.target && e.target.tagName) || '')) {
      var el = $('#match-search');
      if (el) { e.preventDefault(); el.focus(); }
    }
  });
}

/* ------------------------------------------------------- 25. štart */
function boot() {
  loadPrefs();
  initBrowserInputs();
  var allowedPoll = [1000, 2000, 5000, 10000, 0];
  if (allowedPoll.indexOf(S.poll.interval) < 0) S.poll.interval = 2000;
  if (!TOKEN) { var w = $('#token-warning'); if (w) w.hidden = false; }
  var pi = $('#poll-interval');
  if (pi) pi.value = String(S.poll.interval);
  var marketSize = $('#market-page-size');
  if (marketSize) {
    if ([50, 80, 100, 200].indexOf(S.markets.limit) < 0) S.markets.limit = 80;
    marketSize.value = String(S.markets.limit);
  }
  var cSize = $('#compare-page-size');
  if (cSize) {
    if ([25, 50, 100].indexOf(S.compare.pageSize) < 0) S.compare.pageSize = 50;
    cSize.value = String(S.compare.pageSize);
  }
  bindEvents();
  setView(String(location.hash || '').replace('#', '') || 'zapasy', true);
  applyPollInterval(S.poll.interval);
  setInterval(updateAges, 1000);
  pollState(true);
}
if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
else boot();
})();