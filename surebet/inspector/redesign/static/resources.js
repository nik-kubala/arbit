import { fmt, h, ico, isNum, svgEl } from './core.js';
import { lineChart } from './charts.js';

const spans = { '1h': 3600, '6h': 21600, '24h': 86400, '48h': 172800, '14d': 1209600 };
const gap = { '1h': 450, '6h': 1350, '24h': 5400, '48h': 5400, '14d': 32400 };
const ranges = { '1h': '1 h', '6h': '6 h', '24h': '24 h', '48h': '48 h', '14d': '14 dní' };
const longRange = range => range === '48h' || range === '14d';
const historyEnd = (data, range) => longRange(range) && isNum(data.ram_history_at)
  ? Math.min(data.ram_history_at, data.now) : data.now;
const metrics = { cpu: 'CPU', disk: 'Disk', io: 'I/O', network: 'Sieť' };
const localGap = { '1h': 105, '6h': 270, '24h': 900 };
const monitorFreshSec = 45;
const kind = { cpu: 'CPU', ram: 'RAM', disk: 'Disk', network: 'Sieť' };
const byTime = (a, b) => a[0] - b[0];
export function memorySize(n) {
  if (!isNum(n)) return '–';
  const small = Math.abs(n) < 1024;
  const value = small ? n : n / 1024;
  return `${fmt.dec(value, Number.isInteger(value) ? 0 : small ? 1 : 2)} ${small ? 'MiB' : 'GiB'}`;
}
const rate = n => isNum(n) ? (n < 1048576 ? `${fmt.dec(n / 1024, 1)} KiB/s` : `${fmt.dec(n / 1048576, 2)} MiB/s`) : '–';
const percent = (free, total) => isNum(free) && isNum(total) && total > 0 && free <= total
  ? (total - free) * 100 / total : null;
const note = (...text) => h('span', { class: 'rs-note' }, ...text);
const panel = (...kids) => h('section', { class: 'obs-panel' }, ...kids);
const bar = (...kids) => h('div', { class: 'obs-bar' }, ...kids);

export function resourceStatus(data) {
  const mb = data?.current?.headroom_mb;
  if (data?.state === 'stale' || data?.monitor_state === 'stale') return { tone: 'warning', text: 'Neaktuálna vzorka' };
  if (data?.state !== 'fresh' || data.monitor_state !== 'fresh' || !isNum(mb)) {
    return { tone: 'warning', text: 'Rezerva RAM nedostupná' };
  }
  if (mb < 0) return { tone: 'error', text: 'RAM pod prahom STOP' };
  if (mb < 1024) return { tone: 'warning', text: 'Nízka rezerva RAM' };
  return { tone: 'success', text: 'Dostatočná rezerva RAM' };
}

export function metricSeries(data, range, key) {
  const memory = ['available_mb', 'minimum_mb', 'cpu_psi'].includes(key);
  const measured = memory ? data.ram?.[range] : null;
  const source = measured?.length || longRange(range) ? measured : data.series;
  const divisor = key.endsWith('_bps') ? 1048576 : key.endsWith('_mb') ? 1024 : 1;
  const end = historyEnd(data, range);
  const points = (source || []).filter(p => isNum(p.at) && p.at <= end && p.at >= end - spans[range])
    .map(p => {
      const v = key === 'disk' ? percent(p.disk_free_mb, p.disk_total_mb) : p[key];
      return [p.at, isNum(v) ? v / divisor : null];
    });
  return points.some(p => isNum(p[1])) ? points.sort(byTime) : [];
}

export function coverageNote(data, range, metric) {
  if (!longRange(range)) {
    const sparse = key => {
      const points = metricSeries(data, range, key);
      const limit = key === 'available_mb' && data.ram?.[range]?.length ? gap[range] : localGap[range];
      return !points.length || points[0][0] > data.now - spans[range] + limit ||
        points.at(-1)[0] < data.now - limit ||
        points.some(([at, v], i) => v == null || (i && at - points[i - 1][0] > limit));
    };
    const keys = { cpu: ['cpu_pct'], disk: ['disk'], io: ['read_bps', 'write_bps'], network: ['rx_bps', 'tx_bps'] };
    const missing = [sparse('available_mb') && 'RAM', keys[metric].some(sparse) && metrics[metric]].filter(Boolean);
    return missing.length ? `Neúplné · ${missing.join(', ')}` : '';
  }
  const target = range === '48h' ? 48 : 56;
  const end = historyEnd(data, range);
  const points = (data.ram?.[range] || []).filter(p => isNum(p.available_mb) && isNum(p.at) &&
    p.at <= end && p.at >= end - spans[range]);
  const n = points.every(p => Number.isSafeInteger(p.samples) && p.samples > 0)
    ? points.reduce((sum, p) => sum + p.samples, 0) : null;
  // The monitor sleeps 5 s after work. Report the measured interval, including
  // both window edges; flag gaps longer than two nominal polling intervals.
  const known = points.length && points.every(p => isNum(p.max_gap_s) && p.max_gap_s >= 0);
  const longest = known ? Math.max(...points.map(p => p.max_gap_s)) : null;
  const partial = points.length !== target || data.incomplete || n == null || !known || longest > 10;
  return `${partial ? 'Neúplné · ' : ''}${points.length}/${target} úsekov · ${fmt.num(n)} vzoriek RAM` +
    (known ? ` · najdlhší odstup ${fmt.dec(longest, 1)} s` : '') +
    (isNum(data.ram_history_at) ? ` · do ${fmt.time(end)}` : '');
}

const statuses = { active: 'Beží', inactive: 'Vypnutá', failed: 'Chyba', activating: 'Štartuje' };
const stateLabel = state => typeof state === 'string' && Object.hasOwn(statuses, state) ? statuses[state] : 'Neznámy';
const badge = (tone, text) => h('span', { class: 'rs-status', dataset: { tone }, role: 'status' }, text);

function monitorSummary(data) {
  const fresh = data.state === 'fresh' && data.monitor_state === 'fresh';
  const guard = fresh ? data.guard : null;
  const approved = guard?.approved === true ? 'áno' : guard?.approved === false ? 'nie' : 'neznáme';
  const tone = guard?.state === 'failed' ? 'error'
    : guard?.state === 'active' && guard.approved === true ? 'neutral' : 'warning';
  const stop = guard?.last_stop_at;
  const count = fresh && Number.isSafeInteger(data.alert_count) && data.alert_count >= 0 ? data.alert_count : null;
  const pss = fresh ? data.pss_state : null;
  return bar(badge(tone, `Stav stráže zberu: ${stateLabel(guard?.state)}`),
    note(`Schválenie: ${approved}`),
    note(`Posledný STOP: ${isNum(stop) && stop > 0 && stop <= data.host_at ? fmt.dateTime(stop) : 'neznámy'}`),
    badge(count > 0 ? 'warning' : 'neutral', `Upozornenia monitora: ${fmt.num(count)}`),
    note(`PSS: ${pss === 'available' ? 'dostupné' : pss === 'partial' ? 'neúplné' : 'nedostupné'}`));
}

function summary(data) {
  const c = data.current || {};
  const status = resourceStatus(data);
  const stat = (title, value, detail) => h('div', h('small', title), h('strong', value), note(detail));
  const disk = percent(c.disk_free_mb, c.disk_total_mb);
  return [
    h('div', { class: 'obs-stats rs-stats' },
      stat('Rezerva do STOP', memorySize(c.headroom_mb), `Dostupné ${memorySize(c.available_mb)} · prah ${memorySize(data.baseline_mb)}`),
      stat('Využitie CPU', fmt.pct(c.cpu_pct, 1), `RAM ${fmt.pct(percent(c.available_mb, c.total_mb), 1)} z ${memorySize(c.total_mb)}`),
      stat('Obsadenie disku', fmt.pct(disk, 1), `Voľné ${memorySize(c.disk_free_mb)} z ${memorySize(c.disk_total_mb)}`),
      stat('Príjem zo siete', rate(c.rx_bps), `Odoslané ${rate(c.tx_bps)}`)),
    bar(badge(status.tone, status.text),
      data.incomplete ? note('Časť histórie RAM chýba') : null,
      note(ico('refresh', { size: 13 }), data.host_at ? ` Monitor ${fmt.dateTime(data.host_at)}` : ' Monitor nedostupný',
        ' · obnova 15 s')),
    monitorSummary(data),
  ];
}

function plot(data, range, lines, label, unit, width) {
  const series = lines.map(([key, name, color]) => ({
    name, points: metricSeries(data, range, key), color: `var(--${color})`,
    gapLimit: longRange(range) || (key === 'available_mb' && data.ram?.[range]?.length)
      ? gap[range] : localGap[range],
  }));
  if (!series.some(s => s.points.length)) return h('div', { class: 'rs-empty' }, 'Bez meraní v tomto období');
  if (lines[0][0] === 'available_mb' && isNum(data.baseline_mb)) {
    const points = series[0].points;
    if (points.length) series.push({ name: 'STOP', color: 'var(--error)',
      points: [points[0], points.at(-1)].map(p => [p[0], data.baseline_mb / 1024]) });
  }
  const single = series.every(s => s.points.length < 2 || s.points[0][0] === s.points.at(-1)[0]);
  const xFmt = range === '14d' ? t => fmt.dayLabel(t, data.now)
    : range === '48h' ? t => `${new Date(t * 1000).getDate()}. ${fmt.time(t)}` : fmt.time;
  return h('div', { class: 'rs-plot' },
    lineChart(series, { width, height: 156, xFmt, xTicks: single ? 1 : width > 400 ? 5 : 3, label,
      yFmt: v => fmt.dec(v, Math.abs(v) < 1 && v !== 0 ? 3 : 1), zero: unit !== 'GiB' }),
    h('div', { class: 'rs-key' }, series.map(s =>
      h('span', h('i', { style: { backgroundColor: s.color } }), s.name)), note(unit)));
}

function controls(name, labels, active, select) {
  return h('div', { class: 'rs-choice', role: 'group', 'aria-label': name },
    Object.entries(labels).map(([id, label]) => h('button', { type: 'button', 'aria-pressed': String(id === active),
      dataset: { focus: id }, onclick: () => select(id) }, label)));
}

function trends(data, state, update, width) {
  const { range, metric } = state;
  const long = longRange(range);
  const step = range === '48h' ? '1 h' : '6 h';
  const ram = [['available_mb', 'Dostupná', 'c1']];
  if (long) ram.push(['minimum_mb', 'Minimum', 'c4']);
  const [lines, unit, detail] = long
    ? [[['cpu_psi', 'Čakanie na CPU', 'c2']], '%', `PSI · čas čakania úloh, priemer za ${step}`]
    : {
      cpu: [[['cpu_pct', 'Využitie CPU', 'c4']], '%', 'Všetky jadrá'],
      disk: [[['disk', 'Obsadenie disku', 'c4']], '%', 'Dátový disk'],
      io: [[['read_bps', 'Čítanie', 'c4'], ['write_bps', 'Zápis', 'c2']], 'MiB/s',
        `Čítanie ${rate(data.current?.read_bps)} · zápis ${rate(data.current?.write_bps)}`],
      network: [[['rx_bps', 'Príjem', 'c4'], ['tx_bps', 'Odosielanie', 'c2']], 'MiB/s',
        'Bez lokálnej slučky · virtuálne rozhrania môžu prenos započítať viackrát'],
    }[metric];
  return [
    bar(h('h2', 'História'), note(coverageNote(data, range, metric)),
      controls('Obdobie', ranges, range, id => update('range', id))),
    h('div', { class: 'rs-pair' },
      panel(bar(h('h2', 'Pamäť'), note(long ? `Priemer a minimum za ${step}` : 'Dostupná RAM')),
        plot(data, range, ram, 'Dostupná pamäť a prah STOP', 'GiB', width)),
      panel(bar(long ? h('h2', 'Tlak na CPU') : controls('Metrika', metrics, metric, id => update('metric', id)), note(detail)),
        plot(data, range, lines, lines[0][1], unit, width),
        !long && metric === 'io' ? note('I/O sa meria od štartu Inspectora. Po reštarte môže časť histórie chýbať.') : null)),
  ];
}

function services(data, state, update) {
  // Older snapshots were ordered by RAM alone. Keep failures visible when collapsed.
  const rows = [...(data.services || [])].sort((a, b) => Number(b.active === 'failed') - Number(a.active === 'failed'));
  const count = rows.filter(r => r.commit).length;
  const drift = data.drift === true ? 'Rôzne revízie' : data.drift === false ? 'Zhodné známe revízie' : 'Bez porovnania revízií';
  const td = (...children) => h('td', ...children);
  const processMemory = s => {
    if (!data.pss_expires_at || !s.pids) return null;
    return h('div', { class: 'rs-note rs-memory' },
      h('span', `RSS ${memorySize(s.rss_mb)}`),
      h('span', `PSS ${memorySize(s.pss_mb)} · ${fmt.num(s.pss_pids)}/${fmt.num(s.pids)}`));
  };
  return panel(bar(h('h2', 'Služby'), rows.length ? h('span', { class: 'rs-status',
    dataset: { tone: data.drift ? 'warning' : 'neutral' } }, `${drift} · ${count}/${rows.length}`) : null),
    rows.length ? [
      h('table', { class: 'obs-table', 'aria-label': 'Využitie podľa služby' },
        h('thead', h('tr', ['Služba', 'Stav', 'RAM', 'CPU', 'Reštarty', 'Commit'].map(t => h('th', { scope: 'col' }, t)))),
        h('tbody', rows.slice(0, state.expanded ? rows.length : 6).map(s =>
          h('tr', h('th', { scope: 'row' }, s.name), td(stateLabel(s.active)),
            td(memorySize(s.memory_mb), processMemory(s)),
            td(fmt.pct(s.cpu_pct, 1)), td(fmt.num(s.restarts)), td(s.commit || '–'))))),
      bar(note('RAM = cgroup · RSS a PSS za strom služby · PSS: zmerané / nájdené procesy · 100 % CPU = jedno jadro · – bez údaja'),
        rows.length > 6 ? h('button', { class: 'rs-link', dataset: { focus: 'more' },
          onclick: () => update('expanded', !state.expanded) }, state.expanded ? 'Zobraziť menej' : `Všetky služby (${rows.length})`) : null),
    ] : note('Zoznam služieb nie je dostupný.'));
}

function httpSources(data, now) {
  const rows = data.state === 'fresh' && data.monitor_state === 'fresh' ? data.http_sources || [] : [];
  const clock = t => new Date(t * 1000).toLocaleTimeString('sk-SK', { hour12: false });
  const count = n => h('td', n > 0 ? badge('warning', fmt.num(n)) : fmt.num(n));
  return panel(bar(h('h2', 'HTTP odpovede zberačov'), note('PREMATCH · posledných 60 s do času merania')),
    rows.length ? [
      h('table', { class: 'obs-table rs-http', 'aria-label': 'HTTP odpovede podľa zdroja' },
        h('thead', h('tr', ['Zdroj', 'HTTP 403', 'HTTP 429', 'Odpovede · interval'].map(t => h('th', { scope: 'col' }, t)))),
        h('tbody', rows.map(r => {
          const current = isNum(r.expires_at) && r.expires_at > now && isNum(r.at) && isNum(r.since);
          return h('tr', h('th', { scope: 'row' }, r.name, note(r.mode === 'cdp' ? 'CDP' : 'HTTP')),
            count(current ? r.http_403 : null), count(current ? r.http_429 : null),
            h('td', current ? `${fmt.num(r.responses)} · ${clock(r.since)} – ${clock(r.at)}` : '–'));
        }))),
      note('HTTP: dokončené odpovede. CDP: sieťové odpovede karty vrátane externých zdrojov. – bez čerstvého merania.'),
    ] : note('Merania zdrojov nie sú dostupné.'));
}

export function backupStatus(b) {
  const warning = text => ({ tone: 'warning', text });
  if (b.state === 'unconfigured') return warning('Zálohy nie sú nastavené');
  if (b.state === 'empty') return warning('Bez záloh');
  if (b.state === 'unavailable') {
    return warning(b.verify_status === 'stale' ? 'Kontrola už nie je aktuálna' : 'Údaje nedostupné');
  }
  const failed = b.verify_status === 'failed';
  const verified = b.verify_status === 'ok' && isNum(b.checked_at) && isNum(b.latest_at) && b.checked_at >= b.latest_at;
  const risks = [];
  if (b.missing_databases > 0) risks.push('Chýba databáza zálohy');
  else if (b.state === 'partial') risks.push('Neúplný archív');
  if (b.latest_stale || b.state === 'stale') risks.push('Záloha staršia ako 36 h');
  if (verified && b.state === 'available' && !risks.length) return { tone: 'success', text: 'Posledná záloha overená' };
  const check = failed ? 'Kontrola obnovy zlyhala' : b.verify_status === 'stale' ? 'Kontrola už nie je aktuálna'
    : verified ? 'Posledná dostupná overená' : 'Výsledok kontroly neznámy';
  return { tone: failed ? 'error' : 'warning', text: [...risks, check].join(' · ') };
}

function backups(data) {
  const b = data.backup || {};
  const { tone, text } = backupStatus(b);
  return panel(h('h2', 'Zálohy BetTrackera'),
    h('span', { class: 'rs-status', dataset: { tone } }, text),
    h('dl', [['Posledná dostupná', fmt.dateTime(b.latest_at)],
      ['Kontrola obnovy', fmt.dateTime(b.checked_at)],
      ['Pri vytvorení', `${fmt.num(b.published)} / ${fmt.num(b.count)}`],
      ['Dní s potvrdením', fmt.num(b.published_days)],
      ['Retencia (rôzne dni)', b.retention_unit === 'days' && b.retention ? fmt.num(b.retention) : 'Neznáma']]
      .map(([term, value]) => [h('dt', term), h('dd', value)])),
    note('Kontrola obnovy sa týka poslednej dostupnej zálohy. Za každý deň retencie zostáva najnovšia overená kópia podľa času v Bratislave.'));
}

function flamegraph(frames) {
  const rects = (frames || []).filter(f => Array.isArray(f) && f.length === 5 &&
    f.slice(0, 4).every(v => isNum(v) && v >= 0 && v <= 100000) && f[2] && f[3]);
  if (!rects.length) return note('Graf nie je dostupný.');
  const width = Math.max(...rects.map(([x, , w]) => x + w));
  const top = Math.min(...rects.map(([, y]) => y));
  const height = Math.max(...rects.map(([, y, , h]) => y + h)) - top;
  const svg = svgEl('svg', { viewBox: `0 ${top} ${width} ${height}`, role: 'img', 'aria-label': 'Uložený plameňový graf' });
  for (const [x, y, w, h, label] of rects) {
    const g = svgEl('g');
    g.append(svgEl('rect', { x, y, width: w, height: h, fill: `var(--c${1 + Math.round(y / h) % 4})`,
      stroke: 'var(--surface)', 'vector-effect': 'non-scaling-stroke' }));
    if (label) {
      const title = svgEl('title');
      title.textContent = label;
      g.append(title);
      if (w > (label.length + 2) * h * .45) {
        const text = svgEl('text', { x: x + h * .3, y: y + h * .72, 'font-size': h * .62, fill: 'var(--bg)' });
        text.textContent = label;
        g.append(text);
      }
    }
    svg.append(g);
  }
  return h('div', { class: 'rs-flame' }, svg);
}

export function profileLabel(p) {
  const duration = p.duration_s < .0001 ? '< 0,1 ms' : p.duration_s < 1
    ? `${fmt.dec(p.duration_s * 1000, 1)} ms` : `${fmt.dec(p.duration_s, 2)} s`;
  const service = p.service === 'fortuna' ? 'Fortuna (surebet-server-fortuna.service)' : p.service;
  return `${p.offline ? 'Offline · ' : ''}${service} · ${kind[p.kind]} · ${fmt.dateTime(p.at)} · ${duration}`;
}

export function profileSource(source) {
  const descriptions = {
    'py-spy': 'py-spy · aktívne zásobníky Pythonu',
    perf: 'perf · vzorky CPU',
    sigprof: 'SIGPROF · hlavné vlákno Pythonu',
    tracemalloc: 'tracemalloc · živé alokácie na konci merania',
    memray: 'Memray · živé alokácie v maxime',
    file: 'Súbor · logické čítanie a zápis vrátane vyrovnávacej pamäte',
    select: 'select · čakanie na čitateľnosť soketu vrátane časových limitov',
  };
  return Object.hasOwn(descriptions, source) ? descriptions[source] : 'Zdroj merania neznámy';
}

function profiles(data, state, update) {
  const items = data.profiles?.items || [];
  const selected = items.find(p => p.key === state.profile) || items[0];
  const title = h('h2', 'Uložené profily');
  if (!selected) return panel(title, note(({ empty: 'Zatiaľ bez profilov.', unconfigured: 'Adresár profilov nie je nastavený.' })[data.profiles?.state]
    || 'Profily nie sú dostupné.'));
  const options = items.map((p, i) => h('option', { value: p.key, selected: p === selected },
    `${i + 1}. ${profileLabel(p)}${p.frame_limit ? ' · bez grafu' : ''}`));
  const spots = selected.hotspots || [];
  const peak = spots[0]?.value || 1;
  return panel(bar(title, h('select', { class: 'select', 'aria-label': 'Uložený profil', dataset: { focus: 'profile' },
    onchange: e => update('profile', e.target.value) }, options)),
  bar(note(profileSource(selected.source)),
    data.profiles.state === 'partial' ? note('Časť profilov alebo grafov chýba.') : null),
  spots.some(s => s.label === 'other') ? note('„other“ spája názvy mimo povoleného zoznamu.') : null,
  h('div', { class: 'rs-profile' }, selected.frame_limit
    ? note('Graf sa nezmestil do spoločného limitu 4 096 rámcov. Hodnoty profilu sú dostupné.')
    : flamegraph(selected.frames),
    h('div', h('h3', selected.unit === 'ns' ? 'Najdlhšie čakania' : 'Najväčšie podiely'),
      spots.length ? spots.slice(0, 6).map(({ label, value }) =>
        h('div', { class: 'rs-spot' }, h('code', label), h('span', fmt.num(value), ' ',
          ({ bytes: 'B', samples: 'vzoriek', ns: 'ns' })[selected.unit]),
          h('progress', { max: peak, value, 'aria-label': label }))) : note('Bez údajov o funkciách.'))));
}

async function loadSnapshot(signal) {
  const response = await fetch('/api/resources', { cache: 'no-store', credentials: 'omit', signal });
  if (!response.ok) throw new Error('unavailable');
  return response.json();
}

export function mountResources(root, { doc = document, load = loadSnapshot } = {}) {
  const state = { range: '1h', metric: 'cpu', expanded: false, profile: null };
  let closed = false, timer, expiry, pssExpiry, httpExpiry, request, data, live, profilePanel, profileKey;
  let latestHost = 0, latestSample = 0, latestNow = 0, deniedThrough = 0;
  let serverOffset = -Infinity;
  function clearExpiry() {
    clearTimeout(expiry);
    clearTimeout(pssExpiry);
    clearTimeout(httpExpiry);
  }
  function expireMonitor() {
    clearExpiry();
    data = { ...data, monitor_state: 'stale', services: [], drift: null,
      current: { ...data.current, available_mb: null, total_mb: null, headroom_mb: null,
        disk_free_mb: null, disk_total_mb: null } };
    draw();
  }
  function draw() {
    const focus = doc.activeElement?.dataset?.focus;
    const width = Math.max(240, (root.clientWidth > 790 ? (root.clientWidth - 16) / 2 : root.clientWidth) - 42);
    if (!live) {
      live = h('div', { class: 'rs-live' });
      root.replaceChildren(live);
    }
    const now = (Date.now() + serverOffset) / 1000;
    clearTimeout(httpExpiry);
    if (data.monitor_state === 'fresh') {
      const deadlines = (data.http_sources || []).map(r => r.expires_at).filter(t => isNum(t) && t > now);
      if (deadlines.length) httpExpiry = setTimeout(draw, Math.ceil((Math.min(...deadlines) - now) * 1000));
    }
    live.replaceChildren(...summary(data), ...trends(data, state, update, width),
      h('div', { class: 'rs-split' }, services(data, state, update), backups(data)), httpSources(data, now));
    // Keep the native select and the scrollable SVG mounted on a normal refresh.
    const items = data.profiles?.items || [];
    if (!items.some(p => p.key === state.profile)) state.profile = items[0]?.key ?? null;
    const nextKey = JSON.stringify([state.profile, data.profiles]);
    if (nextKey !== profileKey) {
      const next = profiles(data, state, update);
      if (profilePanel) profilePanel.replaceWith(next);
      else root.append(next);
      profilePanel = next;
      profileKey = nextKey;
    }
    if (focus && doc.activeElement?.dataset?.focus !== focus) {
      Array.from(root.querySelectorAll('[data-focus]')).find(el => el.dataset.focus === focus)?.focus({ preventScroll: true });
    }
  }
  function update(key, value) {
    state[key] = value;
    draw();
  }
  async function refresh() {
    clearTimeout(timer);
    request?.abort();
    if (closed || doc.hidden) return;
    const ctrl = request = new AbortController();
    const started = Date.now();
    const timeout = setTimeout(() => ctrl.abort(), 8000);
    ctrl.signal.addEventListener('abort', () => clearTimeout(timeout), { once: true });
    try {
      const next = await load(ctrl.signal);
      if (closed || ctrl !== request || doc.hidden) return;
      if (ctrl.signal.aborted) throw ctrl.signal.reason;
      clearExpiry();
      data = next;
      const { now, host_at: host, sampled_at: sampled } = data;
      const regressed = now < latestNow || host < latestHost || sampled < latestSample;
      if (isNum(now) && now > 0) {
        latestNow = Math.max(latestNow, now);
        // Keep server time advancing between polls, including time spent waiting
        // for the response. Replaying a snapshot must never move it backwards.
        serverOffset = Math.max(serverOffset, now * 1000 - started);
        if (isNum(host) && host <= now) latestHost = Math.max(latestHost, host);
        if (isNum(sampled) && sampled <= now) latestSample = Math.max(latestSample, sampled);
      }
      if (data.state !== 'fresh' || data.monitor_state !== 'fresh' || data.guard?.approved !== true) {
        deniedThrough = latestNow;
      }
      if (data.state === 'fresh' && data.monitor_state === 'fresh') {
        if (regressed || !isNum(now) || !isNum(host) || !isNum(sampled) ||
            host <= 0 || host > sampled || sampled > now) {
          deniedThrough = latestNow;
          return expireMonitor();
        }
        if (data.guard?.approved === true && now <= deniedThrough) data = { ...data, guard: null };
        const current = Date.now() + serverOffset;
        const validFor = (host + monitorFreshSec) * 1000 - current;
        if (validFor < 0) return expireMonitor();
        expiry = setTimeout(expireMonitor, Math.floor(validFor) + 1);
        const remaining = isNum(data.pss_expires_at) ? data.pss_expires_at * 1000 - current : 0;
        if (remaining <= 0) data = { ...data, pss_state: 'unavailable', pss_expires_at: null };
        else pssExpiry = setTimeout(() => {
          data = { ...data, pss_state: 'unavailable', pss_expires_at: null };
          draw();
        }, Math.ceil(remaining));
      }
      draw();
    } catch {
      if (!closed && ctrl === request && !doc.hidden) {
        clearExpiry();
        deniedThrough = latestNow;
        live = profilePanel = profileKey = null;
        root.replaceChildren(panel(h('h2', 'Diagnostika je nedostupná'), note('Ďalší pokus o 15 sekúnd.')));
      }
    } finally {
      clearTimeout(timeout);
      if (!closed && ctrl === request && !doc.hidden) timer = setTimeout(refresh, 15000);
    }
  }
  root.textContent = 'Načítavam merania…';
  doc.addEventListener('visibilitychange', refresh);
  refresh();
  return () => {
    closed = true;
    doc.removeEventListener('visibilitychange', refresh);
    clearTimeout(timer);
    clearExpiry();
    request?.abort();
    root.replaceChildren();
  };
}
